"""`lesto setup`: the one configuration wizard of every installer (ADR-0013 §5; TKT-196). Stdlib only (the database
rules it calls import SQLAlchemy and psycopg lazily, inside the call), the same code on Linux and macOS.

  sudo lesto setup                                          interactive
  sudo lesto setup --unattended [--answers-file FILE]       no prompts; answers from FILE and LESTO_SETUP_* (env wins)
  sudo lesto setup --first-admin [--admin NAME --password-stdin | --unattended]
                                                            only the first administrator, once Lesto has started
                                                            (lesto/first_admin.py, TKT-257); writes no settings

What it asks, in order (defaults in brackets): the database (sqlite | postgresql); for PostgreSQL the host, port
[5432], database [lesto], user [lesto], password (hidden input) and sslmode; the port (the first free one in
7654..7777, probed on 127.0.0.1 now); the network (loopback | all); the public web address (blank if none; TKT-296:
with one that is not loopback or *.ts.net, Lesto requires accounts from its first start); the access (TKT-335, below).
The data, config and log paths are fixed by the ADR and are not asked. It never asks for a user's password.

Access (TKT-335; ADR-0017 §6, amendment 2026-12-29). A service install is closed by default: the wizard writes
LESTO_AUTH=accounts, so from its first start the board shows only its login page and the API needs a login or a
token, whether or not a user exists yet. Token-free mode (no LESTO_AUTH line: on a loopback bind, while no user
exists, a request without credentials is the local admin) is an explicit answer: "yes" to "Open without a login on
this machine only?" (default no; accepted: yes, y, local-only, no, n, accounts), or LESTO_SETUP_ACCESS=local-only
unattended (accounts | local-only, in any case; anything else is exit 2). The question is not asked, and local-only is refused,
with network `all` or a public web address: there Lesto requires accounts whatever the file says. A config.env that
exists already is never closed, and never left open, behind the operator's back. Interactively, a file that leaves
the board open gets a warning and the question without a default: Enter asks again, yes keeps it, no closes it (a
file that requires accounts keeps the default no). Unattended without LESTO_SETUP_ACCESS the LESTO_AUTH line, or
the lack of one, stays as it is, with a warning on stderr when that leaves the board open. With a *.ts.net public
address the question names `tailscale serve`, the proxy that answer is for, and rules out Funnel.

What it writes, through lesto/secrets.py (temp file, mode before content, fsync, replace, directory fsync):
/etc/lesto/config.env (0644, no secret: LESTO_PORT, LESTO_HOST + LESTO_ALLOW_REMOTE when not loopback,
LESTO_AUTH=accounts unless the answer was local-only, LESTO_DATABASE_URL without a password +
LESTO_DB_PASSWORD_FILE, LESTO_PUBLIC_URL when an address was given) and /etc/lesto/db-password (0600, the service
account's, PostgreSQL only, removed when the database becomes SQLite). The old config is kept as config.env.bak.
It never starts the server, never creates a table, never touches the data dir (the first start does Alembic with the
pre-migrate snapshot) and never makes a token (install.sh does, once the service is up; run by hand it prints the
command). For the same reason it cannot create the first administrator while it writes the settings: there is no
database yet. That is the separate step `lesto setup --first-admin`, which install.sh runs after the health wait
and this run names in its last lines. The step is the only part that starts another process (`lesto user add`, as
the service account, the password on its standard input).

Exit codes are the whole integration contract: 0 written; 1 an error while writing (the previous config is intact);
2 refused, nothing written (invalid input, not root, a running instance on the chosen port or a held lesto.lock, a
foreign or used database per lesto/storage/dbrules.py); 3 the PostgreSQL connection test failed (unattended) or the
person aborted. Nothing is written on 2 or 3.

Unattended keys (KEY=VALUE answers file, or the environment of the `setup` process): LESTO_SETUP_DB, _PORT (1024-65535
or auto), _BIND (loopback | all), _PG_HOST, _PG_PORT, _PG_NAME, _PG_USER, _PG_SSLMODE, _PG_SSLROOTCERT (for verify-ca and
verify-full), _PG_PASSWORD_FILE or _PG_PASSWORD (never a flag), _SKIP_DB_TEST (1: skip only the connection test),
_ACK_EXISTING_SQLITE (1: choose PostgreSQL although <data dir>/lesto.db holds a board; the file stays untouched),
_PUBLIC_URL (the public web address; left out: the one in config.env stays; none: removed), _ACCESS (accounts |
local-only; left out: accounts on a first run, what config.env says on a later one), and _TOKEN_FILE (install.sh's,
ignored here).

Before anything else, as root: on the zip nothing; on any other install the check of lesto/layout.py that root may run
this interpreter at all (a virtual environment that root made; TKT-310), and then, for the configuration run, the
service account and the three directories are created when they are missing (layout.prepare, install.sh's names and
modes). A refusal there is exit 2 with nothing written; a failed step is exit 1.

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

from lesto import configfile
from lesto import layout as install_layout
from lesto import publicurl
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
MANAGED = ("LESTO_PORT", "LESTO_HOST", "LESTO_ALLOW_REMOTE", "LESTO_AUTH", "LESTO_DATABASE_URL",
           "LESTO_DB_PASSWORD_FILE", "LESTO_PUBLIC_URL")
# Database settings the wizard does not manage; found in config.env they would fight the URL it writes.
AUTH_KEYS = configfile.names("AUTH")     # LESTO_AUTH, BATON_AUTH, TICKETING_AUTH: the server reads all three
CONFLICTS = ("LESTO_DB", "LESTO_DB_TYPE", "LESTO_DB_HOST", "LESTO_DB_PORT", "LESTO_DB_NAME", "LESTO_DB_USER",
             "LESTO_DB_SSLMODE", "LESTO_DB_SSLROOTCERT", "LESTO_DB_OPTIONS", "LESTO_DB_PASSWORD")
KNOWN_KEYS = tuple(PREFIX + k for k in ("DB", "PORT", "BIND", "PG_HOST", "PG_PORT", "PG_NAME", "PG_USER", "PG_SSLMODE",
                                         "PG_SSLROOTCERT", "PG_PASSWORD_FILE", "PG_PASSWORD", "SKIP_DB_TEST",
                                         "ACK_EXISTING_SQLITE", "TOKEN_FILE", "PUBLIC_URL", "ACCESS"))
USAGE = ("usage: lesto setup [--unattended [--answers-file FILE]]   (root; answers: LESTO_SETUP_* keys)\n"
         "       lesto setup --first-admin [--admin NAME --password-stdin | --unattended]   (root; once Lesto runs)")
ALL_WARNING = ("Network 'all' (LESTO_HOST=0.0.0.0, LESTO_ALLOW_REMOTE=1) lets every device that can reach this machine "
               "talk to Lesto. The API then requires a login or a token (make the first user with "
               "`lesto user add NAME --admin --local`), and Lesto does not encrypt the connection. Never open it to "
               "the internet. The supported ways to reach the board from other devices are Tailscale Serve or a reverse "
               "proxy with TLS (README, Remote access).")
NO_PUBLIC_URL = "none"        # the answer that removes a public address already in config.env
PUBLIC_URL_INTRO = ("Public web address: the address people open in a browser when a domain and a TLS proxy point at "
                    "this server, e.g. https://lesto.example.com (blank if none"
                    f"; \"{NO_PUBLIC_URL}\" removes the current one).")
PUBLIC_URL_NOTE = ("With a public address Lesto requires accounts from its first start: nothing is open without a "
                   "login or a token. Create the first admin at this terminal once the service runs:\n"
                   "  sudo lesto user add NAME --admin --local")
PLAIN_URL_WARNING = ("warning: that public address is http, not https: passwords and session cookies would cross the "
                     "network unencrypted. Put TLS in front and use the https:// address.")
AUTH_NONE_WARNING = ("warning: {config} sets LESTO_AUTH=none, and Lesto refuses to start with that and a public "
                     "address. Remove the LESTO_AUTH line before starting the service.")
# Access (TKT-335): a service install requires accounts unless the operator says it is used on this machine only.
ACCESS_ACCOUNTS, ACCESS_LOCAL = "accounts", "local-only"
AUTH_ACCOUNTS_LINE = "LESTO_AUTH=accounts"
TOKEN_COMMAND = "sudo lesto token create admin --scope admin --local"
FIRST_ADMIN_COMMAND = "sudo lesto setup --first-admin"
ACCESS_INTRO = ("Access: Lesto requires accounts. The board shows only its login page, and the first administrator "
                f"is made at this terminal ({FIRST_ADMIN_COMMAND}).")
ACCESS_QUESTION = ("Open without a login on this machine only? Only choose this if nothing, no proxy or tunnel, "
                   "forwards to this port (yes or no)")
# With a *.ts.net address `tailscale serve` is the proxy this answer is for, so the question names it.
ACCESS_QUESTION_TAILNET = ("Open without a login for the people on your tailnet, with `tailscale serve`? Never with "
                           "Tailscale Funnel or another proxy (yes or no)")
ACCESS_EXPLICIT = "answer yes (keep it open) or no (require accounts)"
ACCESS_LOCAL_NOTE_TAILNET = ("Access: without a login, while the board has no user, for every program on this "
                             "machine and every device on your tailnet that reaches it through `tailscale serve` "
                             "(no LESTO_AUTH=accounts line): each of them is the admin. Tailscale Funnel makes the "
                             "board public: before you turn Funnel on, or put any other proxy in front, answer no "
                             "in this wizard (unattended: LESTO_SETUP_ACCESS=accounts), or set LESTO_AUTH=accounts "
                             "in {config} (change the LESTO_AUTH line that is there: the first one counts) and sudo "
                             "lesto service restart.")
ACCESS_OPEN_NOW = ("warning: {config} has no LESTO_AUTH=accounts line: while this board has no user, it is open "
                   "without a login to everything that reaches its port on this machine. The next question has "
                   "no default: answer no unless you mean to keep it open.")
ACCESS_NOT_ASKED = ("Access: accounts are required with {why}, so opening the board without a login is not "
                    "offered.")
ACCESS_ACCOUNTS_NOTE = ("Access: accounts are required (LESTO_AUTH=accounts). From its first start the board shows "
                        "only its login page, and the API, the lesto command and agents (lesto mcp) on this machine "
                        "need a login or a token.")
ACCESS_LOCAL_NOTE = ("Access: without a login, on this machine only, while the board has no user (no "
                     "LESTO_AUTH=accounts line). Every program on this machine is then the admin. Lesto answers 401 "
                     "to a request that shows it came through a proxy, but a proxy or a tunnel that hides it is let "
                     "in as the admin: put nothing in front of this port. To require accounts: answer no in this "
                     "wizard (unattended: LESTO_SETUP_ACCESS=accounts), or set LESTO_AUTH=accounts in {config} "
                     "(change the LESTO_AUTH line that is there: the first one counts) and sudo lesto service "
                     "restart.")
ACCESS_KEPT_OPEN = ("warning: {config} was written without LESTO_AUTH=accounts and no LESTO_SETUP_ACCESS answer was "
                    "given, so it stays as it was: while this board has no user it is open without a login to "
                    "everything that reaches its port on this machine, a reverse proxy or a tunnel included. New "
                    "installs require accounts. To close this one: give LESTO_SETUP_ACCESS=accounts with the other "
                    "answers of this run, or set LESTO_AUTH=accounts in that file (change a LESTO_AUTH line that is "
                    "there, the first one counts; add the line if there is none) and sudo lesto service restart; "
                    f"then {FIRST_ADMIN_COMMAND}.")
ACCESS_OPENED = ("warning: {config} required accounts and no longer does: the LESTO_AUTH line was removed because the "
                 "answer was to open the board without a login. While it has no user, everything that reaches its "
                 "port on this machine is the admin.")
REQUIRE_TOKEN_NOTE = ("note: {config} also sets LESTO_REQUIRE_TOKEN, which requires a login or a token by itself: "
                      "the board is not open without a login until that line is removed too.")
TOKEN_NOTE = ("The lesto command and agents on this machine need a token. The first admin token, once Lesto is "
              "running (run as root it is written as the service account; shown once: keep it as LESTO_TOKEN, or "
              "in a file of mode 600 that LESTO_TOKEN_FILE names):\n"
              f"  {TOKEN_COMMAND}")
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
    log_file: Path = None     # LESTO_LOG_FILE of the commands run as the service account (first_admin.py)

    @property
    def backup(self):
        return self.config.with_name(self.config.name + ".bak")


def default_layout(platform=None):
    mac = (platform or sys.platform) == "darwin"
    account = "_lesto" if mac else "lesto"
    return Layout(config=Path("/etc/lesto/config.env"), password=Path("/etc/lesto/db-password"),
                  data_dir=Path("/Library/Application Support/Lesto" if mac else "/var/lib/lesto"),
                  service_user=account, service_group=account,
                  log_file=Path("/Library/Logs/Lesto/server.log" if mac else "/var/log/lesto/server.log"))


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

    def read_line(self):
        """One line of standard input as it is, without its line ending (--password-stdin)."""
        return self._line()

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
    public_url: str = None    # LESTO_PUBLIC_URL as written
    auth: str = None          # LESTO_AUTH as the server reads it (first line, newest prefix); None: no such line
    auth_lines: list = None   # every LESTO_AUTH line (and BATON_/TICKETING_) as written, in the file's order
    require_token: bool = False  # LESTO_REQUIRE_TOKEN is on (lines the wizard does not manage)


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
    cur = Current(kept=[], auth_lines=[])
    try:
        raw = layout.config.read_bytes()
        text = raw.decode("utf-8")
    except FileNotFoundError:
        return cur
    except (OSError, UnicodeDecodeError) as e:
        raise Stop(WRITE_ERROR, f"cannot read {layout.config}: {e}; nothing was written") from None
    cur.exists, cur.raw = True, raw
    # As the server reads it (lesto/configfile.py): the FIRST line of a key counts. A reader that took the last
    # one would rewrite `LESTO_AUTH=accounts` + `LESTO_AUTH=none`, a closed board, into an open one.
    values = configfile.values(text)
    cur.auth = configfile.setting(values, "AUTH")
    cur.require_token = configfile.is_on(values, "REQUIRE_TOKEN")
    for line in text.splitlines():
        stripped = line.strip()
        key, sep, value = stripped.partition("=")
        key = key.strip()
        if stripped.startswith("#") or not sep:
            if not stripped.startswith(HEADER_MARK):
                cur.kept.append(line)
            continue
        if key in AUTH_KEYS:
            cur.auth_lines.append(line)     # LESTO_AUTH and its older spellings: kept or replaced together
        elif key not in MANAGED:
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
    cur.public_url = values.get("LESTO_PUBLIC_URL") or None  # kept as written, even when the wizard couldn't read it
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


def current_access(cur):
    """What the existing config.env says about access, as the server reads it: None when there is no file;
    local-only for no LESTO_AUTH line, an empty one or `none`; accounts for anything else (a value the server does
    not know fails closed there too) and for LESTO_REQUIRE_TOKEN."""
    if not cur.exists:
        return None
    if (cur.auth or "").strip().lower() in ("", "none") and not cur.require_token:
        return ACCESS_LOCAL
    return ACCESS_ACCOUNTS


def access_kept(access, cur):
    """True when the answer says what the file says already: its LESTO_AUTH lines are then not touched."""
    return cur.exists and access == current_access(cur)


def auth_lines(access, cur):
    """The LESTO_AUTH lines to write. An answer that says what the file says leaves every such line exactly as
    written and in the file's order (the server takes the first of a key, so what it reads does not change). A
    different answer drops them all, the older prefixes included, and writes the one line LESTO_AUTH=accounts, or
    none: no earlier or older line is left to defeat it."""
    if access_kept(access, cur):
        return list(cur.auth_lines or [])
    return [AUTH_ACCOUNTS_LINE] if access == ACCESS_ACCOUNTS else []


def forced_accounts(bind, public_url):
    """Why Lesto requires accounts whatever LESTO_AUTH says (words for a message), or None."""
    if bind == "all":
        return "network all"
    if publicurl.kind(public_url) in publicurl.FAIL_CLOSED:
        return "a public web address"
    return None


def default_access(cur, forced):
    """The access when no answer is given: accounts on a first run; on a later one what the file says, except that
    a file without any LESTO_AUTH line gets one when accounts are required anyway (nothing changes for anyone
    now, and taking the public address away later does not open the board)."""
    if not cur.exists or (forced and cur.auth is None):
        return ACCESS_ACCOUNTS
    return current_access(cur)


def describe_current(cur, layout):
    lines = [f"Current settings ({layout.config}):"]
    if cur.db == "postgresql":
        pg = cur.pg
        lines.append(f"  database: postgresql, {pg['user']}@{pg['host']}:{pg['port']}/{pg['name']} "
                     f"(sslmode {pg['sslmode'] or 'default'}, password stored separately, never shown)")
    else:
        lines.append("  database: sqlite")
    lines.append(f"  port: {cur.port if cur.port else 'default'}   network: {cur.bind}")
    lines.append(f"  public web address: {cur.public_url or 'none'}")
    lines.append("  access: " + ("accounts required" if current_access(cur) == ACCESS_ACCOUNTS else
                                 "without a login on this machine while the board has no user"))
    return lines


# ---------------------------------------------------------------------------------------------------- answers

@dataclass
class Answers:
    db: str = "sqlite"
    pg: PgParams = None
    port: int = None
    bind: str = "loopback"
    ack_sqlite: bool = False
    public_url: str = None        # LESTO_PUBLIC_URL as it will be written; None: no such line
    access: str = ACCESS_ACCOUNTS  # accounts | local-only
    access_given: bool = True     # False: nobody answered, the access is default_access()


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


def parse_access(text):
    """LESTO_SETUP_ACCESS: accounts or local-only and nothing else (no yes/no, no abbreviation); upper or lower
    case and white space around it do not matter."""
    t = (text or "").strip().lower()
    if t in (ACCESS_ACCOUNTS, ACCESS_LOCAL):
        return t
    raise ValueError(f"must be {ACCESS_ACCOUNTS} or {ACCESS_LOCAL}")


def parse_access_answer(text):
    """The answer to ACCESS_QUESTION: yes means local-only, no means accounts; the two key values are accepted too."""
    t = (text or "").strip().lower()
    if t in ("yes", "y", ACCESS_LOCAL):
        return ACCESS_LOCAL
    if t in ("no", "n", ACCESS_ACCOUNTS):
        return ACCESS_ACCOUNTS
    raise ValueError("answer yes or no")


def parse_public_url(text, current=None):
    """The public web address to write: blank keeps `current`, "none" means no address, anything else must be an
    http(s) URL with a host (ValueError otherwise). A bare name is not guessed into a URL: http or https matters."""
    t = (text or "").strip()
    if not t:
        return current
    if t.lower() == NO_PUBLIC_URL:
        return None
    parsed = publicurl.parse(t)
    if parsed is None:
        raise ValueError("must be a web address that starts with https:// (or http://), e.g. "
                         f"https://lesto.example.com, or {NO_PUBLIC_URL}")
    return parsed[0]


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
    try:  # left out: the address already in config.env stays (dropping it would silently turn accounts off)
        public_url = parse_public_url(get("PUBLIC_URL"), cur.public_url)
    except ValueError as e:
        raise bad("PUBLIC_URL", f"{e}") from None
    forced = forced_accounts(bind, public_url)
    access_text = get("ACCESS")
    if access_text is None:
        access = default_access(cur, forced)
    else:
        try:
            access = parse_access(access_text)
        except ValueError as e:
            raise bad("ACCESS", f"{e}") from None
        if access == ACCESS_LOCAL and forced:
            raise bad("ACCESS", f"{ACCESS_LOCAL} cannot go with {forced}: there Lesto requires accounts")
    return Answers(db=db, pg=pg, port=port, bind=bind, ack_sqlite=ack == "1", public_url=public_url, access=access,
                   access_given=access_text is not None), skip == "1"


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
    console.say(PUBLIC_URL_INTRO)
    answers.public_url = ask_choice(console, "Public web address (blank if none)",
                                    lambda text: (cur.public_url if text == cur.public_url  # Enter: as it is
                                                  else parse_public_url(text, cur.public_url)), cur.public_url)
    forced = forced_accounts(answers.bind, answers.public_url)
    if forced:
        console.say(ACCESS_NOT_ASKED.format(why=forced))
        answers.access, answers.access_given = default_access(cur, forced), False
    else:
        open_now = current_access(cur) == ACCESS_LOCAL
        if open_now:
            console.say(ACCESS_OPEN_NOW.format(config=layout.config))
        console.say(ACCESS_INTRO)
        question = (ACCESS_QUESTION_TAILNET if publicurl.kind(answers.public_url) == publicurl.TAILNET
                    else ACCESS_QUESTION)

        def explicit(text):     # an open board is neither closed nor kept open by an Enter
            if not text.strip():
                raise ValueError(ACCESS_EXPLICIT)
            return parse_access_answer(text)
        answers.access = ask_choice(console, question, explicit if open_now else parse_access_answer,
                                    None if open_now else "no")
    return answers, check


# ---------------------------------------------------------------------------------------------------- writing

def render(answers, layout, cur):
    """The new config.env text: the header, the managed keys, then every line the wizard does not manage."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    lines = [f"{HEADER_MARK} {VERSION} {stamp}; edit and restart with: sudo lesto service restart",
             f"LESTO_PORT={answers.port}"]
    if answers.bind == "all":
        lines += ["LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1"]
    lines += auth_lines(answers.access, cur)
    custom = cur.password_file and Path(cur.password_file) != layout.password
    if answers.db == "postgresql":
        lines.append(f"LESTO_DATABASE_URL={dbrules.build_database_url(answers.pg)}")
        lines.append(f"LESTO_DB_PASSWORD_FILE={cur.password_file if custom else layout.password}")
    elif custom:
        lines.append(f"LESTO_DB_PASSWORD_FILE={cur.password_file}")  # managed elsewhere: left alone
    if answers.public_url:
        lines.append(f"LESTO_PUBLIC_URL={answers.public_url}")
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

def guard(root, guard_root, create):
    """As root, before anything is read or written: may root run this install, and (create) does the machine have
    the account and the directories. `guard_root` is layout.guard_root, or a test's."""
    if not root or guard_root is None:
        return
    try:
        guard_root(create=create)
    except install_layout.Refused as e:
        raise refuse(str(e)) from None
    except install_layout.Failed as e:
        raise Stop(WRITE_ERROR, f"error: {e}") from None


def run(args, layout, root, console, environ, pg_check, guard_root=None):
    root = is_root() if root is None else root
    if not root:
        raise refuse("refusing: lesto setup must run as root (sudo lesto setup); nothing was written")
    guard(root, guard_root, create=True)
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
    public_kind = publicurl.kind(answers.public_url)
    fail_closed = public_kind in publicurl.FAIL_CLOSED
    if public_kind in (publicurl.PUBLIC, publicurl.TAILNET) and not answers.public_url.startswith("https://"):
        console.warn(PLAIN_URL_WARNING)
    if fail_closed and access_kept(answers.access, cur) and (cur.auth or "").strip().lower() == "none":
        console.warn(AUTH_NONE_WARNING.format(config=layout.config))
    closed = answers.access == ACCESS_ACCOUNTS or bool(forced_accounts(answers.bind, answers.public_url))
    if not closed and not answers.access_given:
        console.warn(ACCESS_KEPT_OPEN.format(config=layout.config))
    if not closed and current_access(cur) == ACCESS_ACCOUNTS and not cur.require_token:
        console.warn(ACCESS_OPENED.format(config=layout.config))     # asked for, and still said where it is seen
    done = write_all(answers, layout, cur, console)
    for line in done:
        console.say(line)
    if answers.public_url:
        console.say(f"public web address {answers.public_url}")
        if fail_closed:
            console.say(PUBLIC_URL_NOTE)
    console.say(f"port {answers.port}, network {answers.bind}, database {answers.db}. Nothing was started and the "
                "database was not touched: the first start creates and migrates it.")
    if answers.access == ACCESS_ACCOUNTS:
        console.say(ACCESS_ACCOUNTS_NOTE)
    elif not closed:
        console.say((ACCESS_LOCAL_NOTE_TAILNET if public_kind == publicurl.TAILNET else ACCESS_LOCAL_NOTE)
                    .format(config=layout.config))
    if answers.access == ACCESS_LOCAL and cur.require_token:
        console.say(REQUIRE_TOKEN_NOTE.format(config=layout.config))
    if answers.bind == "all":
        console.say("Tokens are required on every interface. Once Lesto is running, create the first admin token with:\n"
                    f"  {TOKEN_COMMAND}")
    elif closed:
        console.say(TOKEN_NOTE)
    console.say("Next: sudo lesto service restart (or, on a fresh install, sudo lesto service install and start).")
    if not closed:
        console.say("First administrator (the board then asks for a login), once Lesto is running: "
                    f"{FIRST_ADMIN_COMMAND}   (install.sh asks by itself)")
    elif answers.db == "sqlite" and not (layout.data_dir / "lesto.db").exists():
        console.say(f"Nobody can sign in yet: once Lesto is running, {FIRST_ADMIN_COMMAND}   (install.sh asks by "
                    "itself)")
    else:
        console.say(f"If the board has no user yet, nobody can sign in: once Lesto is running, {FIRST_ADMIN_COMMAND}"
                    "   (install.sh asks by itself)")
    return OK


class QuietParser(argparse.ArgumentParser):
    """argparse quotes what it does not know, and a mistyped `--password SECRET` would put a password on the
    terminal and in an installer's log. This one names no value (TKT-257)."""

    def error(self, message):
        print("refusing: arguments this command does not know (a password is never an argument)\n" + USAGE,
              file=sys.stderr)
        raise SystemExit(REFUSED)


def main(argv=None, *, layout=None, root=None, console=None, environ=None, pg_check=dbrules.check_postgres,
         runner=None, guard_root=None):
    """`lesto setup`. The keyword arguments exist for the tests only (a layout on a temp directory, a pretend uid, a
    scripted console, a fake environment, a stub connection test, a stand-in for the install check); the CLI passes
    none of them. The install check (layout.guard_root) runs whenever the real paths are used: a test that passes
    its own layout gets none unless it passes `guard_root` too."""
    if guard_root is None and layout is None:
        guard_root = install_layout.guard_root
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = QuietParser(prog="lesto setup", add_help=False, usage=USAGE, allow_abbrev=False)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--unattended", action="store_true")
    parser.add_argument("--answers-file")
    parser.add_argument("--first-admin", action="store_true")
    parser.add_argument("--admin", metavar="NAME")
    parser.add_argument("--password-stdin", action="store_true")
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
    if (args.admin is not None or args.password_stdin) and not args.first_admin:
        print("refusing: --admin and --password-stdin belong to --first-admin (the first administrator is created "
              "once Lesto has started, not while the settings are written)\n" + USAGE, file=sys.stderr)
        return REFUSED
    if args.first_admin and args.answers_file:
        print("refusing: --first-admin takes no --answers-file (a password is never kept in a file)\n" + USAGE,
              file=sys.stderr)
        return REFUSED
    console = console or Console()
    environ = os.environ if environ is None else environ
    try:
        if args.first_admin:
            from lesto import first_admin   # the only part of the wizard that starts another process
            try:
                as_root = is_root() if root is None else root
                guard(as_root, guard_root, create=False)    # the check only: this step creates no account
                return first_admin.run(args, layout or default_layout(), as_root,
                                       console, environ, runner=runner or first_admin.subprocess.run)
            except first_admin.Refused as e:
                console.warn(str(e))
                return e.code
        return run(args, layout or default_layout(), root, console, environ, pg_check, guard_root)
    except Stop as stop:
        if stop.args and stop.args[0]:
            console.warn(str(stop.args[0]))
        return stop.code
    except KeyboardInterrupt:
        console.warn("aborted: nothing was written")
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
