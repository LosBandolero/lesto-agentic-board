#!/usr/bin/env python3
"""Lesto — a minimal local Jira-like tracker (formerly "Baton", before that "Ticketing").

Python stdlib + SQLite, plus SQLAlchemy and Alembic for schema migrations (ADR-0010; run from .venv, bin/setup).
Serves a REST API under /api and the web board UI at /.

Settings come from env vars, or from config.env in the data dir (KEY=VALUE lines; real env
vars win). Every LESTO_* name also accepts its pre-rename BATON_* and TICKETING_* spellings
(the new name wins when both are set; TKT-99):
  LESTO_HOST  (default 127.0.0.1)
  LESTO_PORT  (default 7777)
  LESTO_DB    a SQLite file (default <data dir>/lesto.db; an existing baton.db or ticketing.db there is renamed to it)
  LESTO_DATABASE_URL, or LESTO_DB_TYPE/HOST/PORT/NAME/USER/SSLMODE/SSLROOTCERT/OPTIONS: another database, and
              LESTO_DB_PASSWORD_FILE (a 0600 file owned by the running user, else exit 2 before the bind; TKT-194)
              or LESTO_DB_PASSWORD its password (lesto/storage/dbconfig.py; TKT-120)
  LESTO_CONFIG_FILE  the settings file (default <data dir>/config.env); environment only, a packaged install sets it
              to /etc/lesto/config.env (ADR-0013 §3; TKT-196). `lesto db`, `restore`, `snapshot` and `token --local` follow it
              When it is set and the file is not there, accounts are required (as LESTO_AUTH=accounts) unless
              LESTO_AUTH is set in the environment (TKT-340)
  LESTO_DATA_DIR  config.env, logs, snapshots and exports, and the default DB (default: the folder of LESTO_DB,
              else ./data in a checkout, else for a pip/pipx install the platform data dir, e.g.
              ~/Library/Application Support/lesto or ~/.local/share/lesto; TKT-62)
  LESTO_UMASK  the umask for what the server creates, octal (default 077: the data dir 0700, the database and
              snapshots 0600; TKT-329). Existing folders and files are never chmod'ed
  LESTO_MIRROR_DIR  optional off-machine copy of snapshots: any folder (an external disk, a NAS mount, a synced folder)
  LESTO_ALLOWED_HOSTS  extra Host names the board answers to (default *.ts.net, or nothing when LESTO_PUBLIC_URL
                has a public host; TKT-51). The host of LESTO_PUBLIC_URL is always answered (TKT-296)
  LESTO_ALLOW_REMOTE  1 to allow a LESTO_HOST that is not loopback (TKT-57)
  LESTO_REQUIRE_TOKEN  1 to require API tokens on a loopback bind too (always required off-loopback; TKT-84)
  LESTO_AUTH  none | accounts (TKT-243, ADR-0017 §6). Unset: none on a loopback bind while no user exists, accounts
              from the first user on. accounts is forced off-loopback; LESTO_REQUIRE_TOKEN=1 is an alias for it
  LESTO_SESSION_IDLE_DAYS (14), LESTO_SESSION_MAX_DAYS (90)  a login session's idle timeout and absolute lifetime
  LESTO_MAX_TOKENS_PER_USER (20)  how many live tokens a user may create for themselves (POST /api/v1/me/tokens)
  LESTO_TRUSTED_PROXIES  addresses or CIDRs whose X-Forwarded-For names the client (default: loopback)
  LESTO_LOGIN_ALLOW  addresses or CIDRs (an office, a VPN exit) whose logins skip the per-username slow lane and
              the per-address limit; the per-name-and-address limit stays (default: none; TKT-294, TKT-325)
  LESTO_HASH_CONCURRENCY  password hashes computed at once (default 2; each scrypt takes ~128 MB)
  LESTO_REQUEST_TIMEOUT_SECONDS  a connection that sends or takes nothing for this long is closed (default 30; TKT-244)
  LESTO_MAX_CONNECTIONS  connections served at once; more get 503 at once (default 100; TKT-244)
  LESTO_RATE_READ (1200), LESTO_RATE_WRITE (300)  API requests a minute per token or signed-in user, reads and
              writes apart; LESTO_RATE_ADDR (6000) per client address; 0 = unlimited. Over it: 429 + Retry-After.
              LESTO_RATE_LIMIT=off switches all three off (TKT-111, ADR-0009 §10)
  LESTO_FACES_DIR  portrait photos (<name>.jpg + <name>-bust.jpg); default static/faces, "off" for none (TKT-59)
  LESTO_AUTO_MIGRATE  0 to leave pending schema migrations to `lesto db upgrade` (default 1; TKT-68)
  LESTO_FAILURE_BACKOFF_SECONDS  wait before exiting after a failed start, for launchd (default 60; TKT-68)
  PostgreSQL only (TKT-121): LESTO_DB_POOL_SIZE/_TIMEOUT/_RECYCLE, LESTO_DB_LEASE_CHECK_SECONDS,
              LESTO_DB_LEASE_WAIT_SECONDS, LESTO_EXPORT_MINUTES (the JSON export that replaces snapshots)
  (see README for the rest)
"""
import dataclasses
import errno
import functools
import hashlib
import io
import ipaddress
import json
import os
import re
import selectors
import shlex
import shutil
import socket
import sqlite3
import stat
import sys
import threading
import time
import traceback
import unicodedata
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
NAME = "Lesto"  # the product name in log lines and the Server header (TKT-99)
# Settings prefixes, newest first: Lesto (TKT-99), then Baton (TKT-15), then the original Ticketing.
ENV_PREFIXES = ("LESTO_", "BATON_", "TICKETING_")


def _load_config_file(path):
    """Load KEY=VALUE lines into os.environ without overriding real env vars."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), os.path.expanduser(value))


def env(name, default=None):
    """LESTO_<name>, falling back to the pre-rename BATON_<name>, then TICKETING_<name>."""
    for prefix in ENV_PREFIXES:
        if f"{prefix}{name}" in os.environ:
            return os.environ[f"{prefix}{name}"]
    return default


def platform_data_dir(app="lesto"):
    """Where a pip/pipx install keeps its data (TKT-62): the platform's per-user data folder."""
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / app
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / app
    xdg = os.environ.get("XDG_DATA_HOME", "")
    return (Path(xdg) if os.path.isabs(xdg) else home / ".local" / "share") / app


# A git checkout has bin/start next to server.py; an installed package (lesto/server.py in site-packages,
# TKT-62) has not. Only an installed copy moves its data out of its own folder.
IN_CHECKOUT = (ROOT / "bin" / "start").is_file()

# The data layer (ADR-0010) is the lesto.storage package: lesto/storage/ in a checkout, and inside the installed
# package for a wheel. `python -I` leaves the script's folder off sys.path, so a checkout puts itself back.
if IN_CHECKOUT and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto.storage import dbconfig  # noqa: E402 -- stdlib: which database, its password, redaction (TKT-120)
from lesto.storage import durability  # noqa: E402 -- stdlib sqlite3: integrity check, snapshots
from lesto.storage import sidecar  # noqa: E402 -- stdlib: state.json, rollback detection (ADR-0009 A.4, TKT-107)
from lesto.storage import engine as engines, pgserver  # noqa: E402 -- PostgreSQL: URL, pool, checks, lease
from lesto.storage import runner as migrations  # noqa: E402 -- needs SQLAlchemy (.venv); Alembic stays lazy
from lesto.api import v1 as api_v1  # noqa: E402 -- the /api/v1 route table and handlers (TKT-104, TKT-105)
from lesto.api.errors import ApiError, detail as api_detail  # noqa: E402
from lesto.api.routing import scope_allows  # noqa: E402
from lesto import layout  # noqa: E402 -- stdlib: which kind of install this is, for the restart hints (TKT-334)
from lesto import accounts  # noqa: E402 -- stdlib: password hashing, account rules, login throttle (TKT-243)
from lesto import publicurl  # noqa: E402 -- stdlib: what LESTO_PUBLIC_URL says about who can reach us (TKT-296)
from lesto import ratelimit  # noqa: E402 -- stdlib: the API rate limits, in memory (TKT-111)
from lesto.notify import telegram as telegram_api, worker as notify_worker  # noqa: E402 -- TKT-231, stdlib + Store
from lesto.storage.repos.labels import decode as decode_labels, encode as encode_labels  # noqa: E402
from lesto.storage.repos.sessions import LastSeenBuffer  # noqa: E402
from lesto.storage.repos.tokens import LastUsedBuffer  # noqa: E402
from lesto.storage.store import (RequestContext, Store, StoreBusy, StoreUnavailable,  # noqa: E402
                                 new_request_id, SYSTEM as SYSTEM_CTX)


def default_data_dir():
    """LESTO_DATA_DIR, else ./data in a checkout (as always), else the platform data dir. Never site-packages."""
    v = env("DATA_DIR")
    if v and v.strip():
        return Path(v).expanduser().resolve()
    return ROOT / "data" if IN_CHECKOUT else platform_data_dir()


def data_dir():
    """The data dir (ADR-0010 §1, TKT-120): config.env, logs, snapshots and exports, also when the database is
    external. LESTO_DATA_DIR; else the parent of LESTO_DB, so an instance pointed at another DB file (tests,
    experiments) never picks up production settings such as the live mirror folder (TKT-14); else
    default_data_dir(). Only real env vars count here: config.env is read from the result."""
    v = env("DATA_DIR")
    if v and v.strip():
        return Path(v).expanduser().resolve()
    db = env("DB")
    if db and db.strip():
        return Path(db).expanduser().parent
    return default_data_dir()


DATA_DIR = data_dir()
DEFAULT_DB = default_data_dir() / "lesto.db"
# Names the default DB had before a rename, newest first; migrate_legacy_db adopts the first one found.
LEGACY_DB_NAMES = ("baton.db", "ticketing.db")  # TKT-99, TKT-15


def config_file():
    """LESTO_CONFIG_FILE (ADR-0013 §3, TKT-196): the file the settings are read from, a packaged install's
    /etc/lesto/config.env. Only a real environment variable counts: the setting names the file that would
    otherwise be read, so a line inside config.env can't move it. Default: <data dir>/config.env, as ever."""
    v = env("CONFIG_FILE")
    if v and v.strip():
        return Path(v).expanduser().resolve()
    return DATA_DIR / "config.env"


CONFIG_FILE = config_file()
# TKT-340: a settings file that was named and is not there. Only a service definition (the packaged unit and plist
# set LESTO_CONFIG_FILE) or a person who sets the variable names one; a checkout, `lesto serve` and pipx never do,
# and their default <data dir>/config.env is optional as ever. Read from the real environment, before the file is
# loaded, as config_file() reads it. "Not there" is what _load_config_file takes as nothing to load: not a file.
CONFIG_MISSING = bool((env("CONFIG_FILE") or "").strip()) and not CONFIG_FILE.is_file()
_load_config_file(CONFIG_FILE)

# Which database (ADR-0010 §1): LESTO_DATABASE_URL, the LESTO_DB_* keys, LESTO_DB, or SQLite in the data dir.
# A setting Lesto refuses is kept in CONFIG_PROBLEM: main() and `lesto db` report it and exit before the bind.
# Every log line is scrubbed of the password, however it was given and even if resolving failed.
_scrub = dbconfig.scrubber(dbconfig.known_secrets(env))
CONFIG_PROBLEM = None
try:
    DB_CONFIG = dbconfig.resolve(env, DATA_DIR)
except dbconfig.ConfigError as e:
    DB_CONFIG, CONFIG_PROBLEM = None, str(e)
# The SQLite file. For a refused setting or an external database it is only a placeholder in the data dir, which
# nothing opens: main() and db_main() stop first.
DB_PATH = DB_CONFIG.path if DB_CONFIG is not None and DB_CONFIG.is_sqlite else DATA_DIR / "lesto.db"

HOST = env("HOST", "127.0.0.1")
PORT = int(env("PORT", "7777"))


def is_loopback(host):
    """True if listening on `host` keeps Lesto reachable from this machine only (TKT-57).

    "", 0.0.0.0 and :: (every interface), LAN IPs and names that resolve off-loopback are all exposed.
    """
    h = (host or "").strip().strip("[]").lower().rstrip(".")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h.split("%", 1)[0]).is_loopback
    except ValueError:
        pass
    try:
        addrs = {ai[4][0].split("%", 1)[0] for ai in socket.getaddrinfo(h, None)} if h else set()
    except OSError:
        return False
    return bool(addrs) and all(ipaddress.ip_address(a).is_loopback for a in addrs)


EXPOSED = not is_loopback(HOST)  # reachable from the network: the API then always requires tokens (TKT-84)
ALLOW_REMOTE = env("ALLOW_REMOTE", "").strip().lower() in ("1", "true", "yes")
# Token-free mode (ADR-0009 §4, O2): on a loopback bind without LESTO_REQUIRE_TOKEN, a request without a token is the
# `local` admin (and so is every tailnet device behind `tailscale serve`, which proxies from 127.0.0.1). Any other
# bind, or LESTO_REQUIRE_TOKEN=1, requires `Authorization: Bearer <token>` on every route but the token-free ones.
REQUIRE_TOKEN = env("REQUIRE_TOKEN", "").strip().lower() in ("1", "true", "yes", "on")
# Auth modes (ADR-0017 §6, TKT-243). LESTO_AUTH=none is today's token-free mode and holds only on a loopback bind
# and only while no user exists; accounts needs a session or a token. Unset is none until the first user exists.
# A value we don't know fails closed (accounts) with a warning.
AUTH_SETTING = env("AUTH", "").strip().lower()
# TKT-340: a service whose settings file is missing (`lesto service install` without `lesto setup`, or a deleted
# file) has nothing that says who may use the board, and a proxy in front of it cannot always be told from a local
# program. It then runs as LESTO_AUTH=accounts: the login page and 401, with or without users. LESTO_AUTH=none in
# the environment is the operator's own word and stays. A file that exists is never touched by this rule,
# whatever it says. The server still starts: the first admin and a local token are made at the terminal.
ACCOUNTS_FOR_MISSING_CONFIG = CONFIG_MISSING and AUTH_SETTING == ""
if ACCOUNTS_FOR_MISSING_CONFIG:
    AUTH_SETTING = "accounts"
AUTH_SETTING_PROBLEM = (None if AUTH_SETTING in ("", "none", "accounts") else
                        f"LESTO_AUTH={AUTH_SETTING!r} is not none or accounts; using accounts")
# LESTO_PUBLIC_URL (TKT-296, ADR-0017 §6): the board's address as people open it. A public host (anything but
# loopback and *.ts.net, see lesto/publicurl.py) or a value that can't be read means strangers may arrive through a
# proxy on this machine, from 127.0.0.1: accounts are then required from the first start, before any user exists.
PUBLIC_URL_RAW = (env("PUBLIC_URL") or "").strip()
PUBLIC_URL_PARTS = publicurl.parse(PUBLIC_URL_RAW)  # (url, scheme, host, port) or None
PUBLIC_URL = PUBLIC_URL_PARTS[0] if PUBLIC_URL_PARTS else None
PUBLIC_HOST = PUBLIC_URL_PARTS[2] if PUBLIC_URL_PARTS else None
PUBLIC_ORIGIN = publicurl.origin(PUBLIC_URL)  # (scheme, host, port) or None: what a browser's Origin must equal
PUBLIC_KIND = publicurl.kind(PUBLIC_URL_RAW)
PUBLIC_NAME = PUBLIC_KIND in publicurl.FAIL_CLOSED
# by configuration; see auth_required()
TOKENS_REQUIRED = EXPOSED or REQUIRE_TOKEN or AUTH_SETTING not in ("", "none") or PUBLIC_NAME
# LESTO_AUTH=none with a public name is a mistake, not a mode: main() stops before the bind. (TOKENS_REQUIRED is
# true all the same, so nothing that imports this module is token-free either.)
PUBLIC_NAME_REFUSAL = None
if PUBLIC_NAME and AUTH_SETTING == "none":
    PUBLIC_NAME_REFUSAL = (
        "refusing to start: LESTO_AUTH=none together with LESTO_PUBLIC_URL="
        + (f"{PUBLIC_URL}, a public address" if PUBLIC_KIND == publicurl.PUBLIC else
           "a value that is not an http(s) URL (so it can't be told whether it is public)")
        + ". Behind a proxy every visitor reaches Lesto from 127.0.0.1, so without accounts anyone who finds the "
          "address would be the admin. Remove LESTO_AUTH=none (accounts are then required; make the first admin "
          "with `lesto user add NAME --admin --local`), or remove LESTO_PUBLIC_URL if this board is only used on "
          "this machine")
EXPOSED_REFUSAL = (
    f"refusing to listen on {HOST or '*'}:{PORT}: it is not a loopback address. There the API requires a token and\n"
    "the web board a login, and nothing encrypts the connection. To reach the board from other devices, keep\n"
    "LESTO_HOST=127.0.0.1 and put Tailscale serve (bin/remote-access) or a reverse proxy with auth in front\n"
    "(README: Remote access). To listen there anyway, set LESTO_ALLOW_REMOTE=1.")
EXPOSED_WARNING = "\n".join("WARNING: " + line for line in (
    "*" * 72,
    f"{NAME} is listening on {HOST or '*'}:{PORT}, which is reachable from your network (LESTO_ALLOW_REMOTE=1).",
    "Every API request needs a token (Authorization: Bearer); make the first with `lesto token create --local`.",
    "The web board asks for a login (TKT-245); make the first user with `lesto user add --local`.",
    "Only Host names on the allow-list are answered (localhost, this machine, LESTO_HOST, LESTO_ALLOWED_HOSTS).",
    "Safer: LESTO_HOST=127.0.0.1 behind Tailscale serve (bin/remote-access) or a reverse proxy with auth.",
    "*" * 72))
# TKT-244 (the release plan's §3.5): accounts over plain HTTP on the network. Lesto does not terminate TLS, so an
# off-loopback bind without an https LESTO_PUBLIC_URL sends passwords, session cookies and tokens in the clear.
PLAIN_HTTP_WARNING = "\n".join("WARNING: " + line for line in (
    "!" * 72,
    f"{NAME} is reachable from your network over plain HTTP: passwords, session cookies and API tokens",
    "cross it unencrypted, and anyone on the path can read and reuse them.",
    "Put a TLS proxy or Tailscale serve in front and set LESTO_PUBLIC_URL=https://... (the session cookie then",
    "gets Secure and the __Host- prefix, and browsers are told to use https only).",
    "!" * 72))
STATIC = ROOT / "static"


def _faces_dir():
    """Where portrait photos live (TKT-59). They are optional: without them every face is the generated one.
    LESTO_FACES_DIR picks another folder (relative paths start at the data dir, like config.env), so an
    owner can keep private portraits out of the repo; "off" or an empty value turns photos off."""
    v = env("FACES_DIR")
    if v is None:
        return STATIC / "faces"
    if v.strip().lower() in ("", "off", "none", "0"):
        return None
    return (DATA_DIR / Path(v).expanduser()).resolve()


FACES_DIR = _faces_dir()


def _allowed_host_names():
    """Host names a request may address (TKT-51): loopback, this Mac, LESTO_HOST, the host of LESTO_PUBLIC_URL
    (TKT-296), plus LESTO_ALLOWED_HOSTS.

    Checking Host stops DNS rebinding (an attacker's domain re-resolved to 127.0.0.1 can't read the board).
    LESTO_ALLOWED_HOSTS is comma-separated; "*.example" also matches any subdomain. Its default, *.ts.net,
    covers `tailscale serve`, which forwards the browser's Host (the tailnet name). Only Tailscale can
    publish ts.net DNS, so no one can rebind such a name to this Mac's loopback. With a public LESTO_PUBLIC_URL
    that default is dropped: such a server answers its own name, not every tailnet's. A LESTO_ALLOWED_HOSTS that
    is set is used exactly as written. Names only: the port of a Host header is never compared.
    """
    me = socket.gethostname().lower().rstrip(".")
    short = me.split(".")[0]
    names = {"localhost", "127.0.0.1", "::1", me, short, short + ".local", HOST.lower()} - {"", "0.0.0.0", "::"}
    default = "" if PUBLIC_KIND == publicurl.PUBLIC else "*.ts.net"
    extra = {h.strip().lower().rstrip(".") for h in env("ALLOWED_HOSTS", default).split(",")}
    return frozenset((names | extra | {PUBLIC_HOST or ""}) - {""})


ALLOWED_HOSTS = _allowed_host_names()


def host_allowed(value):
    """True if a Host header value ("name", "name:port", "[::1]:port") or URL host is on the allow-list."""
    host = publicurl.split_host(value)[0]
    if not host:
        return False
    return host in ALLOWED_HOSTS or any(
        a.startswith("*.") and host.endswith(a[1:]) for a in ALLOWED_HOSTS)


def origin_is_this_site(origin, host_header):
    """True if an Origin header names this site by scheme, host and port (TKT-258): the origin of LESTO_PUBLIC_URL,
    or an allowed host with the request's own scheme and port. Asked where a cookie is the credential and the
    browser sent no Sec-Fetch-Site (lesto/api/v1.py, require_same_origin).

    The request's own scheme: Lesto listens on plain http, and X-Forwarded-Proto is never trusted. Only an https
    LESTO_PUBLIC_URL says that a proxy in front speaks https, and then every request is https (so plain http on
    the public name, where anyone on the path can write the page, is another origin) except one addressed to a
    loopback name, which reached the listener directly, as a script on this machine does."""
    direct = publicurl.literal_loopback(publicurl.split_host(host_header)[0])
    return publicurl.same_origin(origin, host_header, "https" if secure_cookies() and not direct else "http",
                                 PUBLIC_ORIGIN, host_allowed)

# A workflow (TKT-35) is an ordered list of statuses, each {id, label, color, kind}. Tickets start in the first one
# and can move between any of them. Kinds: waiting; active (live work, shows time in status); finished (counts
# as complete and unblocks); ready and released (finished, and together they switch on the Release step).
STATUS_KINDS = ("waiting", "active", "finished", "ready", "released")
FINISHED_KINDS = ("finished", "ready", "released")
MAX_STATUSES = 12
DEFAULT_WORKFLOW = "Default"
DEFAULT_WORKFLOW_DESCRIPTION = "The standard ticket life."  # name-neutral for new DBs (TKT-142)
DEFAULT_STATUSES = [
    {"id": "backlog", "label": "Backlog", "color": "#6f6d68", "kind": "waiting"},
    {"id": "in_progress", "label": "In Progress", "color": "#ffb224", "kind": "active"},
    {"id": "in_review", "label": "In Review", "color": "#c39bff", "kind": "active"},
    {"id": "in_test", "label": "In Test", "color": "#79a6ff", "kind": "active"},
    {"id": "done", "label": "Done", "color": "#6fd08c", "kind": "ready"},
    {"id": "released", "label": "Released", "color": "#4fd1c5", "kind": "released"},
]
TYPES = ["story", "task", "bug", "epic", "chore"]
PRIORITIES = ["lowest", "low", "medium", "high", "highest"]

_write_lock = threading.Lock()  # serialises every write and every snapshot (the store takes it first)
_dirty = threading.Event()  # set after any write; backup thread clears it

# The storage layer (ADR-0010 §3, TKT-118): the only way handlers reach the database. Building it opens nothing:
# the first connection is made by the first request, after the bind and startup recovery. The driver is imported
# here, lazily (only the configured database's), so a missing one is a CONFIG_PROBLEM before the bind (§7).
STORE = None
if CONFIG_PROBLEM is None:
    try:
        dbconfig.check_driver(DB_CONFIG)
        STORE = Store.from_config(DB_CONFIG, _write_lock)
    except dbconfig.ConfigError as e:
        CONFIG_PROBLEM = str(e)

# A server database (PostgreSQL, TKT-121; ADR-0010 §3, §6): Lesto doesn't own its files, so there is no integrity
# check, auto-restore, snapshot or file mirror. Startup connects after the bind (with backoff while unreachable),
# checks the server, takes the lease, migrates; a periodic JSON export replaces the snapshots.
EXTERNAL_DB = DB_CONFIG is not None and not DB_CONFIG.is_sqlite

# Token uses (TKT-84): authenticate() notes each one in memory, so reads never turn into writes. last_used_at is
# written at most every LESTO_TOKEN_FLUSH_SECONDS (default hourly, ADR-0010 §11): on a write transaction already
# under way, by token_use_loop when nothing writes, and at shutdown.
LAST_USED = LastUsedBuffer(interval=float(env("TOKEN_FLUSH_SECONDS", "3600")))


# Accounts (TKT-243, ADR-0017). Sessions are rows read on every request, never cached; only last_seen_at is
# buffered like the tokens' last_used_at and written at most every LESTO_SESSION_FLUSH_SECONDS (default hourly), on
# a write already under way, by token_use_loop, at a login and at shutdown. The throttle is memory only.
def _positive(name, default):
    try:
        value = float(env(name, str(default)))
    except ValueError:
        return float(default)
    return value if value > 0 else float(default)


# TKT-244: a slow or silent client must not hold a thread forever, and the number of threads is bounded.
REQUEST_TIMEOUT = _positive("REQUEST_TIMEOUT_SECONDS", 30)
MAX_CONNECTIONS = max(1, int(_positive("MAX_CONNECTIONS", 100)))
SESSION_IDLE = timedelta(days=_positive("SESSION_IDLE_DAYS", 14))
SESSION_MAX = timedelta(days=_positive("SESSION_MAX_DAYS", 90))
MAX_TOKENS_PER_USER = max(1, int(_positive("MAX_TOKENS_PER_USER", 20)))  # live tokens a user may make (TKT-295)
LAST_SEEN = LastSeenBuffer(interval=_positive("SESSION_FLUSH_SECONDS", 3600))
LOGIN_THROTTLE = accounts.LoginThrottle()
TRUSTED_PROXIES, TRUSTED_PROXIES_UNREADABLE = accounts.parse_proxies(env("TRUSTED_PROXIES", ""))
# TKT-111 (ADR-0009 §10): token buckets in memory, per principal (reads and writes apart) and per client address.
# No database access and nothing at startup; lesto/api/v1.py asks it in both request pipelines.
_rate_on, _rates, RATE_LIMIT_PROBLEMS = ratelimit.parse_settings(env)
RATE_LIMITER = ratelimit.RateLimiter(_rates, _rate_on)
# TKT-294, TKT-325: callers from these addresses skip the username's slow lane and the address limit (never the
# pair limit).
LOGIN_ALLOW, LOGIN_ALLOW_UNREADABLE = accounts.parse_networks(env("LOGIN_ALLOW", ""))
DEVICE_KEY = accounts.DeviceKey(DATA_DIR / accounts.DEVICE_KEY_FILE)  # made at the first login, never at startup
accounts.configure(concurrency=_positive("HASH_CONCURRENCY", 2), log=lambda line: log("WARNING: " + line))
# TKT-328: requests that token-free mode refused because they came through a proxy; one log line an hour, and a
# health warning while the last one is that fresh (the proxy's operator sees 401, the machine's owner sees why).
PROXIED_LOG = accounts.ProxiedLog(log=lambda line: log("WARNING: " + line))
USERS_MARKER = DATA_DIR / accounts.USERS_MARKER  # "this instance has had a user", for when the database can't be asked
_users_seen = False  # users are never deleted, so "a user exists" only ever turns true while the server runs


def note_users_exist():
    """Leave the marker file that says this instance has had a user. Best effort: without it users_exist() only
    falls back to token-free mode while the database can't be asked."""
    try:
        accounts.leave_users_marker(DATA_DIR)
    except OSError as e:
        log(f"WARNING: {USERS_MARKER.name} not written: {_first_line(e)}")


def users_exist():
    """True once the database holds a user (ADR-0017 §6: from then on the default mode is accounts). Asked on
    each request that would otherwise be token-free, until it is true: `lesto user add --local` writes while the
    server runs.
    While the database can't be asked (PostgreSQL down, a pending or failed migration) the answer fails closed:
    true, and not remembered, when this instance has ever had a user (the marker file in the data dir, also when
    it can't be read). Only an instance that never had one stays token-free then, exactly as before accounts."""
    global _users_seen
    if _users_seen:
        return True
    if STORE is None or not SCHEMA_STATE.serving or (EXTERNAL_DB and not DB_STATUS["connected"]):
        try:
            return USERS_MARKER.exists()
        except OSError:
            return True
    with STORE.read(SYSTEM_CTX) as tx:
        found = tx.users.count() > 0
    if found:
        _users_seen = True
        note_users_exist()
        log("auth: a user account exists, so requests without a session or a token now get 401 (ADR-0017 §6)")
    return found


def auth_required():
    """False only in token-free mode: a loopback bind, nothing in the configuration asking for accounts, and no
    user in the database. Then a request without credentials is the `local` admin, exactly as before accounts."""
    return TOKENS_REQUIRED or users_exist()


def secure_cookies():
    """Under an https LESTO_PUBLIC_URL the session cookie is Secure and carries the __Host- prefix (ADR-0017 §4)."""
    return bool(PUBLIC_URL) and PUBLIC_URL.lower().startswith("https://")


def _flush_sessions(tx, seen):
    at = datetime.now(timezone.utc)
    tx.sessions.flush_last_seen(seen)
    tx.sessions.prune(at, at - SESSION_IDLE)  # after the flush, so a session in use is never pruned as idle


def flush_token_uses(tx, force=False, sessions_now=False):
    """Inside a write transaction: write the pending token uses and session uses if a flush is due (sessions_now:
    the sessions' regardless, before a login prunes). Put back if the write fails."""
    used, seen = LAST_USED.take_if_due(force), LAST_SEEN.take_if_due(force or sessions_now)
    try:
        if used:
            tx.tokens.flush_last_used(used)
        if seen or sessions_now:
            _flush_sessions(tx, seen or {})
    except Exception:
        LAST_USED.restore(used or {})
        LAST_SEEN.restore(seen or {})
        raise


def flush_token_uses_now(force=False):
    """The same in a write transaction of its own, when the database is serving and writable. Never raises."""
    if not SCHEMA_STATE.serving or (EXTERNAL_DB and (not DB_STATUS["connected"] or
                                                     (LEASE is not None and LEASE.state == "lost"))):
        return
    used, seen = LAST_USED.take_if_due(force), LAST_SEEN.take_if_due(force)
    if not used and not seen:
        return
    try:
        with STORE.write(SYSTEM_CTX, on_commit=mark_dirty) as tx:
            if used:
                tx.tokens.flush_last_used(used)
            if seen:
                _flush_sessions(tx, seen)
    except Exception as e:  # noqa: BLE001 -- a lost last-used time is not worth a crash; try again next time
        LAST_USED.restore(used or {})
        LAST_SEEN.restore(seen or {})
        log(f"writing token and session last-used times failed: {type(e).__name__}: {_first_line(e)}")


def auth_mode_line():
    """The startup line that says who the API trusts (ADR-0009 §4, ADR-0017 §6)."""
    first = ("First admin: `lesto user add NAME --admin --local`; a token for a script: "
             "`lesto token create --local NAME --scope admin`")
    if TOKENS_REQUIRED:
        why = ("the bind is not loopback" if EXPOSED else "LESTO_REQUIRE_TOKEN=1" if REQUIRE_TOKEN
               else "the settings file is missing" if ACCOUNTS_FOR_MISSING_CONFIG
               else f"LESTO_AUTH={AUTH_SETTING}" if AUTH_SETTING not in ("", "none")
               else "LESTO_PUBLIC_URL is a public address" if PUBLIC_KIND == publicurl.PUBLIC
               else "LESTO_PUBLIC_URL can't be read, so it is treated as public")
        return (f"auth: a login or a token is required ({why}); requests without a session cookie or "
                f"Authorization: Bearer get 401. {first}")
    return ("auth: token-free mode on this loopback bind while the database holds no user account: requests without "
            "a token act as the local admin, and so does every device behind `tailscale serve`. A request that "
            "comes through any other reverse proxy gets 401: set LESTO_PUBLIC_URL to the address people open. "
            "Token-free mode ends when the "
            "first user exists (`lesto user add NAME --admin --local`); LESTO_AUTH=accounts or LESTO_REQUIRE_TOKEN=1 "
            "ends it now")


def announce_accounts():
    """At startup, once the database can be asked: look for users now, so the log says at once when a database that
    already has users (a restore, a copy, a restart) is not token-free, and make the hash an unknown username is
    checked against, so the first failed login takes as long as every later one."""
    try:
        if users_exist() or TOKENS_REQUIRED:
            threading.Thread(target=accounts.warm_up, daemon=True, name="lesto-hash-warm-up").start()
    except Exception as e:  # noqa: BLE001 -- the first request asks again
        log(f"auth: could not look for user accounts at startup ({type(e).__name__}); the first request asks again")


def token_use_loop():
    """Flushes token and session uses on an instance that only reads (a write would have carried them)."""
    tick = max(1.0, min(60.0, LAST_USED.interval, LAST_SEEN.interval))
    while True:
        threading.Event().wait(tick)
        flush_token_uses_now()


BACKUP_DIR = Path(env("BACKUP_DIR", DATA_DIR / "backups")).expanduser()
BACKUP_INTERVAL = int(env("BACKUP_SECONDS", str(int(env("BACKUP_MINUTES", "10")) * 60)))
# Tiered retention: the newest N snapshots, then one per hour for 48h,
# one per day for 30 days, one per week for a year. Bounded (~150 files) even
# if something floods snapshots, so history can never be evicted by a burst.
KEEP_RECENT = int(env("BACKUP_KEEP_RECENT", "24"))
# Optional off-machine copy: any folder (external disk, NAS, a synced folder). Gets lesto-latest.db/.json
# plus one .db and .json per day under daily/, kept LESTO_MIRROR_KEEP_DAYS.
MIRROR_DIR = env("MIRROR_DIR", "")
MIRROR_KEEP_DAYS = int(env("MIRROR_KEEP_DAYS", "90"))
# Cards in progress/review/test longer than this turn amber on the board, red after twice as long (TKT-25).
STUCK_DAYS = float(env("STUCK_DAYS", "3"))
# Snapshot file prefixes: new name first; the old ones are still recognised for
# retention, recovery and mirror pruning so pre-rename snapshots keep their value (TKT-15, TKT-99).
SNAP_PREFIX = "lesto-"
SNAP_PREFIXES = ("lesto-", "baton-", "ticketing-")
# Server database only (ADR-0010 §6): the periodic JSON export, <data dir>/exports/lesto-export-<stamp>.json, every
# LESTO_EXPORT_MINUTES (default 60; 0 turns it off) when something changed, at startup and at shutdown, under the
# same tiered retention as snapshots. The mirror gets the JSON only. Never used on SQLite.
EXPORTS_DIR = DATA_DIR / "exports"
EXPORT_PREFIX = f"{SNAP_PREFIX}export-"
EXPORT_INTERVAL = int(float(env("EXPORT_MINUTES", "60")) * 60) if EXTERNAL_DB else 0
# The lease tick (seconds) and how long a starting server waits for a lease another session still holds.
LEASE_CHECK_SECONDS = float(env("DB_LEASE_CHECK_SECONDS", "10")) if EXTERNAL_DB else 0
LEASE_WAIT_SECONDS = float(env("DB_LEASE_WAIT_SECONDS", "15")) if EXTERNAL_DB else 0


# Backup monitoring (TKT-9): failures used to be visible only in server.log.
_status_lock = threading.Lock()
BACKUP_STATUS = {"last_snapshot": None, "last_snapshot_file": None, "last_mirror": None,
                 "backup_error": None, "mirror_error": None, "dirty_since": None,  # times: epoch seconds
                 "mirror_blocked": None,  # {hostname, last_write} of another live mirror owner (TKT-113)
                 "retention_error": None}  # pruning failed after a snapshot that succeeded (TKT-64)


def _set_status(**kw):
    with _status_lock:
        BACKUP_STATUS.update(kw)


def mark_dirty():
    with _status_lock:
        if BACKUP_STATUS["dirty_since"] is None:
            BACKUP_STATUS["dirty_since"] = time.time()
    _dirty.set()


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def backup_health(now_=None):
    """Snapshot/mirror freshness plus human-readable warnings for the UI."""
    now_ = now_ or time.time()
    with _status_lock:
        st = dict(BACKUP_STATUS)
    warnings = []
    be, me = st["backup_error"], st["mirror_error"]
    # health is served to every allowed host, so error messages lose their directories (TKT-55)
    be, me = (e and {**e, "message": hide_paths(e["message"])} for e in (be, me))
    if be and be["at"] > (st["last_snapshot"] or 0):
        warnings.append(f"Snapshots are failing ({be['message']}). Recent changes are not backed up.")
    if MIRROR_DIR and me and me["at"] > (st["last_mirror"] or 0):
        warnings.append(f"Off-machine mirror copy is failing ({me['message']}).")
    re_ = st.get("retention_error")
    if re_:
        warnings.append(f"Retention failed after the snapshot: {hide_paths(re_['message'])}. The snapshot itself is "
                        "fine, but old snapshots are not being pruned.")
    blocked = st.get("mirror_blocked")
    if MIRROR_DIR and blocked:
        copy = " It runs a copy of this database: run only one of them." if blocked.get("copy") else ""
        warnings.append(f"The mirror folder belongs to another running {NAME} instance (host {blocked['hostname']}, "
                        f"last write {blocked['last_write']}). This instance is not mirroring, so it doesn't overwrite "
                        f"that copy. Give each instance its own LESTO_MIRROR_DIR.{copy}")
    # On a server database the "snapshots" are the JSON exports (none when LESTO_EXPORT_MINUTES=0).
    interval = EXPORT_INTERVAL if EXTERNAL_DB else BACKUP_INTERVAL
    overdue = 2 * interval + 60
    if (st["dirty_since"] and now_ - st["dirty_since"] > overdue and not warnings
            and not (EXTERNAL_DB and not interval)):
        warnings.append(f"Changes from {int((now_ - st['dirty_since']) // 60)} min ago are not in any snapshot yet.")
    return {"last_snapshot": _iso(st["last_snapshot"]), "last_snapshot_file": st["last_snapshot_file"],
            "mirror": bool(MIRROR_DIR), "last_mirror": _iso(st["last_mirror"]),
            "backup_error": be and {**be, "at": _iso(be["at"])},
            "mirror_error": me and {**me, "at": _iso(me["at"])},
            "unsaved_since": _iso(st["dirty_since"]), "interval_seconds": interval,
            "warnings": warnings}


def hide_paths(text):
    """Absolute paths in a message cut to their last part ('/Users/me/x/lesto.db' -> '.../lesto.db'), so
    responses don't reveal user names or the directory layout (TKT-55). server.log keeps the full text."""
    if not text:
        return text
    text = re.sub(r"(['\"])[~/][^'\"]*/([^'\"/]*)\1", r"\1.../\2\1", text)  # quoted: may contain spaces
    return re.sub(r"(?<![\w.~/])[~/][^\s'\"]*/([^\s'\"/]*)", r".../\1", text)


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# launchd points stdout/stderr at LOG_FILE and owns that file, so the server rotates it
# itself: rename the file, then dup2 a fresh one onto fds 1 and 2 (TKT-10). Only done
# when stdout really is LOG_FILE (not a terminal, a pipe or a test's own log).
# Under systemd the unit sends stdout/stderr to the journal and the server opens LOG_FILE itself
# (open_own_log, TKT-314), so no root process ever opens a name in the service account's log folder.
LOG_FILE = Path(env("LOG_FILE", DATA_DIR / "logs" / "server.log")).expanduser()
LOG_MAX_BYTES = int(env("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_KEEP = int(env("LOG_KEEP", "5"))  # rotated files server.log.1 .. server.log.N
_log_lock = threading.Lock()


LOG_MODE = 0o640  # owner and group, never others; what install.sh gives the file it creates (layout.log_mode)


def open_log_file():
    """LOG_FILE opened for appending, as whoever runs the server, never through a symbolic link (O_NOFOLLOW) and
    only when it is a regular file (TKT-314). O_NONBLOCK so that a FIFO planted at the name fails instead of
    hanging the start; it means nothing on a regular file. A file this call creates (a first start, every
    rotation) gets mode 0640 whatever the umask (fchmod, TKT-323: the unit's UMask=0077 used to leave 0600, which
    locked out a reader in the service's group after the first rotation). A file that was already there keeps
    the mode it has: it may be the operator's choice. Raises OSError."""
    safe = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)  # neither exists on Windows
    flags = os.O_WRONLY | os.O_APPEND | safe
    for _ in range(3):  # twice is enough unless the name is created and removed between the two opens
        try:
            # O_EXCL tells a file created here from one found here; it never follows a link at the name either
            fd, created = os.open(LOG_FILE, flags | os.O_CREAT | os.O_EXCL, LOG_MODE), True
            break
        except FileExistsError:
            try:
                fd, created = os.open(LOG_FILE, flags), False
                break
            except FileNotFoundError:
                continue
    else:
        raise OSError(errno.EAGAIN, "appears and disappears", str(LOG_FILE))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(LOG_FILE))
        if created and hasattr(os, "fchmod"):
            os.fchmod(fd, LOG_MODE)
    except OSError:
        os.close(fd)
        raise
    return fd


def stdout_is_log_file():
    try:
        out, f = os.fstat(1), os.stat(LOG_FILE)
    except OSError:
        return False
    return (f.st_dev, f.st_ino) == (out.st_dev, out.st_ino)


def open_own_log():
    """Service mode (TKT-314): LESTO_LOG_FILE is set and stdout is not that file (systemd's journal, a pipe), so
    the server opens the file itself and puts it on fds 1 and 2. A no-op when the setting is absent, and when
    stdout already is the file (launchd's StandardOutPath, a checkout's service). If the file cannot be opened (a
    link at its name, a file left by root, a missing folder) one line says so on stderr and logging stays where it
    was: a log is never a reason not to start. Returns True when it redirected."""
    if env("LOG_FILE") is None or stdout_is_log_file():
        return False
    try:
        fd = open_log_file()
    except OSError as e:
        print(f"[{now()}] cannot open the log file {LOG_FILE} ({e.strerror or e}); it is not followed if it is a "
              f"link and never replaced. Logging stays here (under systemd: journalctl -u lesto). Look at what is "
              f"at that name, remove it, and restart.", file=sys.stderr, flush=True)
        return False
    print(f"[{now()}] {NAME} logs to {LOG_FILE} from here on", file=sys.stderr, flush=True)
    sys.stdout.flush()
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    return True


def rotate_log_if_needed():
    try:
        if os.fstat(1).st_size < LOG_MAX_BYTES:
            return False
    except OSError:
        return False
    if not stdout_is_log_file():
        return False
    sys.stdout.flush()
    sys.stderr.flush()
    for i in range(LOG_KEEP - 1, 0, -1):
        older = Path(f"{LOG_FILE}.{i}")
        if older.exists():
            os.replace(older, f"{LOG_FILE}.{i + 1}")
    os.replace(LOG_FILE, f"{LOG_FILE}.1")
    fd = open_log_file()  # a link planted at the name meanwhile is not followed: OSError, logging stays on .1
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    return True


def log(msg):
    """One line (or a traceback) to server.log, with database passwords masked (dbconfig.redact_dsn, TKT-120) and
    the Telegram bot token too, should a line ever hold it (TKT-231)."""
    msg = _scrub(msg)
    if TELEGRAM_TOKEN:
        msg = msg.replace(TELEGRAM_TOKEN, "[telegram token]")
    with _log_lock:
        try:
            rotate_log_if_needed()
        except OSError as e:  # never let log housekeeping take the server down
            print(f"[{now()}] log rotation failed: {e}", flush=True)
        print(f"[{now()}] {msg}", flush=True)


def login_burst(kind, who, address, count):
    """A login-throttle key crossed its limit (TKT-294): one line in the log. The throttle hands over at most one
    per key per 15 minutes and 20 an hour in all, so guesses can't flood it. `who` is how the log names the target
    (an unknown username by two characters only). The same burst is also the `account.login_burst` event (TKT-248):
    v1's _failed() hands it to LOGIN_BURSTS. The line stays: it is what is left when that event is dropped."""
    t = LOGIN_THROTTLE
    if kind == "pair":
        text = f"{count} failed logins for {who} from {address} within {t.window / 60:g} min; that address now waits"
    elif kind == "address":
        text = (f"{count} failed logins from {address} within {t.window / 60:g} min, whatever the username; "
                "that address now waits")
    else:
        text = (f"more than {t.SLOW_LIMIT} failed logins for {who} within {t.SLOW_WINDOW:g} s (the last from "
                f"{address}); new devices wait up to {t.SLOW_WAIT:g} s per try for that name while it lasts")
    log(f"login burst: {text}")


def connect(path=None):
    """A plain sqlite3 connection with the server's PRAGMAs (WAL, synchronous=FULL, ...); the caller closes it.
    Requests never use this: they go through STORE. It is the source side of a snapshot."""
    return durability.connect(path or DB_PATH)


# ---------------------------------------------------------------- durability

def db_is_healthy(path):
    return durability.db_is_healthy(path)


def list_backups():
    """The tiered snapshots, newest first: lesto-<timestamp>.db (or a pre-rename prefix). A snapshot with a reason
    in its name is outside the tiers and never pruned by them: the pre-migrate ones (list_premigrate, their own
    cap) and `lesto snapshot --reason` (TKT-210: `preupgrade-*` under lesto/storage/snapshot.py's cap of 3)."""
    if not BACKUP_DIR.exists():
        return []
    return _newest_first(f for pre in SNAP_PREFIXES for f in BACKUP_DIR.glob(f"{pre}*.db")
                         if _snapshot_time(f) is not None)


# Pre-migrate snapshots (ADR-0010 §4 step 7): lesto-premigrate-<from revision>-<YYYYmmdd-HHMMSS>.db, taken before
# an upgrade. They sit outside the tiered prune (list_backups skips them), under their own cap, and are the last
# recovery candidates. One per <from> revision, so a crash-looping failed upgrade can't fill the disk.
PREMIGRATE = "premigrate-"
PREMIGRATE_KEEP = 3


def list_premigrate():
    """Pre-migrate snapshots, newest first (by the timestamp at the end of the name)."""
    if not BACKUP_DIR.exists():
        return []
    return sorted(BACKUP_DIR.glob(f"{SNAP_PREFIX}{PREMIGRATE}*.db"), key=lambda f: f.stem[-15:], reverse=True)


def premigrate_snapshot(from_revision):
    """Snapshot the database before upgrading it from from_revision; none if one for that revision exists."""
    prefix = f"{SNAP_PREFIX}{PREMIGRATE}{from_revision}-"
    existing = [f for f in list_premigrate() if f.name.startswith(prefix)]
    if existing:
        log(f"pre-migrate snapshot {existing[0].name} already exists for {from_revision}; not taking another")
        return existing[0]
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = BACKUP_DIR / f"{prefix}{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    _snapshot_to(dest)
    doomed = list_premigrate()[PREMIGRATE_KEEP:]
    for f in doomed:
        f.unlink(missing_ok=True)
    log(f"pre-migrate snapshot -> {dest.name}" + (f"; pruned {len(doomed)} old" if doomed else ""))
    return dest


def _strip_prefix(stem):
    for pre in SNAP_PREFIXES:
        if stem.startswith(pre):
            return stem[len(pre):]
    return None


def _newest_first(files):
    """Sort snapshot files by the timestamp in their name (not the name: prefixes differ)."""
    return sorted(files, key=lambda f: _strip_prefix(f.stem) or "", reverse=True)


def _snapshot_time(path):
    try:
        return datetime.strptime(_strip_prefix(path.stem) or "", "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def prune_backups(now_=None):
    """Apply tiered retention to data/backups. Returns the files deleted."""
    doomed = _tiered_doomed(list_backups(), _snapshot_time, now_ or datetime.now())
    for b in doomed:
        b.unlink(missing_ok=True)
    return doomed


def _tiered_doomed(files, time_of, now_):
    """The files (newest first) tiered retention drops: keep the newest KEEP_RECENT, then one per hour for 48h,
    one per day for 30 days, one per week for a year. Shared by snapshots and the JSON exports."""
    seen = {"hour": set(), "day": set(), "week": set()}
    doomed = []
    for i, b in enumerate(files):  # newest first
        t = time_of(b)
        if t is None:
            continue
        age = now_ - t
        buckets = {"hour": t.strftime("%Y%m%d%H"), "day": t.date(), "week": tuple(t.isocalendar()[:2])}
        keep = (i < KEEP_RECENT
                or (age <= timedelta(hours=48) and buckets["hour"] not in seen["hour"])
                or (age <= timedelta(days=30) and buckets["day"] not in seen["day"])
                or (age <= timedelta(days=366) and buckets["week"] not in seen["week"]))
        if keep:
            for k, v in buckets.items():
                seen[k].add(v)
        else:
            doomed.append(b)
    return doomed


def list_exports():
    """The JSON exports of a server database, newest first."""
    if not EXPORTS_DIR.exists():
        return []
    return sorted(EXPORTS_DIR.glob(f"{EXPORT_PREFIX}*.json"), key=lambda f: f.stem[len(EXPORT_PREFIX):], reverse=True)


def _export_time(path):
    try:
        return datetime.strptime(path.stem[len(EXPORT_PREFIX):], "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def prune_exports(now_=None):
    doomed = _tiered_doomed(list_exports(), _export_time, now_ or datetime.now())
    for f in doomed:
        f.unlink(missing_ok=True)
    return doomed


def _write_synced(dest, data):
    """Write `data` to dest atomically and durably: a temp file, fsync'd, renamed into place, directory fsync'd."""
    tmp = dest.with_name(f".{dest.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, dest)
    fd = os.open(dest.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_export(reason="scheduled", after=None):
    """A server database's snapshot (ADR-0010 §6): the portable JSON of GET /api/export, from one REPEATABLE READ
    transaction, written atomically to <data dir>/exports and copied to the mirror (JSON only). The mirror copy and
    pruning run at once, or go into `after` when the caller holds the write lock (_then)."""
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    dest = EXPORTS_DIR / f"{EXPORT_PREFIX}{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    with STORE.read(SYSTEM_CTX) as tx:
        data = json.dumps(export_all(SYSTEM_CTX, tx, {}, {}), indent=1)
    _write_synced(dest, data)
    _set_status(last_snapshot=time.time(), last_snapshot_file=dest.name)
    write_state(reason)
    _then(after, lambda: _finish_export(dest, data, reason))
    return dest


def _then(after, job):
    """Run `job` now, or, when the caller holds the write lock, hand it back in `after` to run once the lock is
    released (TKT-64, Rafael): mirroring into a slow or full folder must never stall writes."""
    if after is None:
        job()
    else:
        after.append(job)


def run_after(jobs):
    """The jobs make_backup/make_export handed back, outside the write lock. Each one is best effort."""
    for job in jobs:
        try:
            job()
        except Exception as e:  # noqa: BLE001 -- the snapshot is taken; only retention can fail here (the mirror
            # copy records its own mirror_error). Bounded retention is a Must preserve: health says so plainly.
            _set_status(retention_error={"at": time.time(), "message": f"{type(e).__name__}: {e}"})
            log(f"retention failed after the snapshot: {type(e).__name__}: {e}")


_after_lock = threading.local()


def run_locked(fn):
    """A "lock"-mode handler (a snapshot): fn() under the write lock, then whatever it deferred, outside it, before
    the response goes out (so POST /backups still answers after its mirror copy, but no write waits for that)."""
    jobs = _after_lock.jobs = []
    try:
        with STORE.locked():
            return fn()
    finally:
        _after_lock.jobs = None
        run_after(jobs)


def deferred():
    """The current lock-mode request's job list, or None (not in one: run at once)."""
    return getattr(_after_lock, "jobs", None)


_mirror_lock = threading.Lock()  # one mirror/prune at a time (the loop, a manual backup, shutdown), never the write lock


def _finish_export(dest, data, reason):
    with _mirror_lock:
        m = mirror_dir()
        if m:
            try:
                m.mkdir(parents=True, exist_ok=True)
                if claim_mirror(m):  # else another live instance owns it: health says so (TKT-113)
                    daily = m / "daily"
                    daily.mkdir(parents=True, exist_ok=True)
                    _atomic_write(m / f"{SNAP_PREFIX}latest.json", data)
                    _atomic_write(daily / f"{SNAP_PREFIX}{datetime.now().strftime('%Y%m%d')}.json", data)
                    cutoff = (datetime.now() - timedelta(days=MIRROR_KEEP_DAYS)).strftime("%Y%m%d")
                    for f in daily.glob(f"{SNAP_PREFIX}*.json"):
                        if (_strip_prefix(f.stem) or cutoff) < cutoff:
                            f.unlink(missing_ok=True)
                    write_mirror_owner(m)
                    _set_status(last_mirror=time.time())
            except Exception as e:  # noqa: BLE001 -- the mirror must never break local exports
                _set_status(mirror_error={"at": time.time(), "message": f"{type(e).__name__}: {e}"})
                log(f"mirror copy failed: {type(e).__name__}: {e}")
        pruned = prune_exports()
        _set_status(retention_error=None)
    log(f"export ({reason}) -> {dest.name}" + (f"; pruned {len(pruned)} old" if pruned else ""))


def _atomic_copy(src, dest):
    tmp = dest.with_name(f".{dest.name}.tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dest)


def _atomic_write(dest, data):
    tmp = dest.with_name(f".{dest.name}.tmp")
    tmp.write_text(data)
    os.replace(tmp, dest)


def mirror_dir():
    return Path(MIRROR_DIR).expanduser() if MIRROR_DIR else None


# One writer per mirror (TKT-113): the folder records who writes it, mirror-owner.json {instance_id, writer,
# hostname, last_write, at, released}. instance_id is the database's own meta.instance_id (revision 0004); writer is
# a hash of this host and the database's real path, because a database restored from the mirror is a copy with the
# same instance id (disaster recovery) and two machines running such copies must still not both write. Another
# writer that wrote within MIRROR_OWNER_INTERVALS backup intervals and didn't release the mirror is live: this
# instance stops mirroring (it never overwrites that copy) and says so in health. A clean shutdown releases the
# mirror, so a new machine takes over at once; after a crash it waits until the old owner has been silent that long.
MIRROR_OWNER_FILE = "mirror-owner.json"
MIRROR_OWNER_INTERVALS = 3
NO_INSTANCE_ID = "instance id unavailable; not mirroring"
_instance_id = None
_writer = None


def mirror_writer():
    """hash(short host, real DB path), computed once: a hostname that changes mid-run (macOS follows DHCP) must not
    make this instance see its own record as another writer's."""
    global _writer
    if _writer is None:
        host = socket.gethostname().split(".")[0].lower()   # "box" and "box.local" are the same machine
        _writer = hashlib.sha256(f"{host}\n{DB_PATH.resolve()}".encode()).hexdigest()[:16]
    return _writer


def load_identity():
    """Read meta.instance_id and fix the writer hash, once, as soon as the schema serves (init_db, recheck_schema,
    external_startup), outside the write lock. A failure is logged and retried by the next heartbeat; until then a
    mirror write reports mirror_error (claim_mirror), never silence."""
    global _instance_id
    mirror_writer()
    if _instance_id is None:
        try:
            with STORE.read(SYSTEM_CTX) as tx:
                _instance_id = tx.meta.instance_id() or None
        except Exception as e:  # noqa: BLE001 -- no id: mirroring waits and says so, it never guesses
            log(f"instance id not readable: {_first_line(e)}")
    return _instance_id


def instance_id():
    """The cached instance id (load_identity), or None. Never reads the database: callers hold the write lock."""
    return _instance_id


def mirror_owner(m):
    """The mirror's owner record, or None (no file, or one that isn't ours to parse)."""
    try:
        data = json.loads((m / MIRROR_OWNER_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("instance_id"), str) else None


def claim_mirror(m, now_=None):
    """True if this instance may write the mirror now: it owns it, nobody does, or the owner went silent. Otherwise
    the other owner is recorded in BACKUP_STATUS["mirror_blocked"] for health, and False. Never writes."""
    now_ = now_ or time.time()
    me = instance_id()
    if me is None:
        _set_status(mirror_error={"at": now_, "message": NO_INSTANCE_ID})
        return False
    owner = mirror_owner(m)
    interval = EXPORT_INTERVAL if EXTERNAL_DB else BACKUP_INTERVAL
    at = owner.get("at") if owner else None
    live = (isinstance(at, (int, float)) and now_ - at < MIRROR_OWNER_INTERVALS * max(interval, 60)
            and not owner.get("released"))
    # Ours: same database and same writer (a record from before `writer` existed counts as ours if the id matches).
    mine = bool(owner) and owner["instance_id"] == me and owner.get("writer", mirror_writer()) == mirror_writer()
    if owner and not mine and live:
        blocked = {"hostname": str(owner.get("hostname") or "?")[:100], "last_write": owner.get("last_write"),
                   "copy": owner["instance_id"] == me}
        if BACKUP_STATUS.get("mirror_blocked") != blocked:
            log(f"mirror {m} belongs to another live {NAME} instance (host {blocked['hostname']!r}, last write "
                f"{blocked['last_write']}" + (", running a copy of this database" if blocked["copy"] else "")
                + "); not mirroring, so its copy is not overwritten")
        _set_status(mirror_blocked=blocked)
        return False
    if owner and not mine and not owner.get("released"):
        log(f"mirror {m}: taking over from instance on host {owner.get('hostname')!r}, silent since "
            f"{owner.get('last_write')}")
    _set_status(mirror_blocked=None)
    return True


def write_mirror_owner(m, now_=None, released=False):
    now_ = now_ or time.time()
    _atomic_write(m / MIRROR_OWNER_FILE, json.dumps({
        "instance_id": instance_id(), "writer": mirror_writer(), "hostname": socket.gethostname(),
        "last_write": _iso(now_), "at": now_, "released": released}, indent=1))


def release_mirror():
    """At a clean shutdown, after the last snapshot: the mirror is free for another machine at once (a crash
    leaves it held until the owner has been silent for MIRROR_OWNER_INTERVALS backup intervals)."""
    m = mirror_dir()
    if not m or not m.is_dir():
        return
    try:
        with _mirror_lock:
            owner = mirror_owner(m)
            if owner and owner["instance_id"] == instance_id() and owner.get("writer") == mirror_writer():
                write_mirror_owner(m, released=True)
    except Exception as e:  # noqa: BLE001 -- shutdown goes on
        log(f"mirror release failed: {type(e).__name__}: {e}")


def mirror_heartbeat():
    """Each backup tick: an owner that has nothing new to copy still says it is alive, so a second instance never
    mistakes an idle owner for a gone one. Best effort, like every mirror write."""
    m = mirror_dir()
    if not m or not m.is_dir():
        return
    if instance_id() is None:
        load_identity()   # startup couldn't read it: retry here, outside the write lock
    try:
        with _mirror_lock:   # not interleaved with a mirror copy
            if claim_mirror(m):
                write_mirror_owner(m)
    except Exception as e:  # noqa: BLE001
        log(f"mirror heartbeat failed: {type(e).__name__}: {e}")


def mirror_snapshot(snapshot):
    """Copy a snapshot (and a JSON export of it) to the off-machine mirror folder. True if it did (False: no
    mirror, or it belongs to another live instance)."""
    m = mirror_dir()
    if not m:
        return False
    m.mkdir(parents=True, exist_ok=True)
    if not claim_mirror(m):
        return False
    daily = m / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    day = datetime.now().strftime("%Y%m%d")
    # The snapshot is opened read-only (durability.open_readonly) and exported through the same repositories as
    # GET /api/export; the store closes its connection when the block ends.
    with Store.sqlite_readonly(snapshot).read(SYSTEM_CTX) as tx:
        export = json.dumps(export_all(SYSTEM_CTX, tx, {}, {}), indent=1)
    _atomic_copy(snapshot, m / f"{SNAP_PREFIX}latest.db")
    _atomic_write(m / f"{SNAP_PREFIX}latest.json", export)
    _atomic_copy(snapshot, daily / f"{SNAP_PREFIX}{day}.db")
    _atomic_write(daily / f"{SNAP_PREFIX}{day}.json", export)
    # A pre-rename baton-latest.* would only go stale and look current to someone restoring by hand.
    # Its content is also in daily/<old prefix><day>.db, which ages out like any other daily copy.
    for pre in SNAP_PREFIXES[1:]:
        for ext in ("db", "json"):
            (m / f"{pre}latest.{ext}").unlink(missing_ok=True)
    cutoff = (datetime.now() - timedelta(days=MIRROR_KEEP_DAYS)).strftime("%Y%m%d")
    for f in (f for pre in SNAP_PREFIXES for f in daily.glob(f"{pre}*.*")):
        if (_strip_prefix(f.stem) or cutoff) < cutoff:
            f.unlink(missing_ok=True)
    write_mirror_owner(m)
    return True


def make_backup(reason="scheduled", after=None):
    """Consistent online snapshot via SQLite's backup API, written atomically. On a server database: the JSON
    export (make_export), which is what Lesto can take of a database it doesn't own the files of. Only the
    snapshot needs the write lock: the mirror copy and pruning run at once, or go into `after` for the caller to
    run once it released the lock (TKT-64)."""
    if EXTERNAL_DB:
        return make_export(reason, after)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = _free_snapshot_path()
    _snapshot_to(dest)
    _set_status(last_snapshot=time.time(), last_snapshot_file=dest.name)
    write_state(reason)
    _then(after, lambda: _finish_backup(dest, reason))
    return dest


def _free_snapshot_path():
    """lesto-<now>.db, or the next second that has no snapshot yet: a snapshot is never overwritten (TKT-240).
    Two in one second otherwise shared a name, so the shutdown snapshot of the stop in `bin/restore` could replace
    the very file being restored."""
    when = datetime.now()
    while (dest := BACKUP_DIR / f"{SNAP_PREFIX}{when:%Y%m%d-%H%M%S}.db").exists():
        when += timedelta(seconds=1)
    return dest


def _finish_backup(dest, reason):
    """After a snapshot, outside the write lock: the mirror copy, then tiered retention, one at a time."""
    with _mirror_lock:
        try:
            if mirror_snapshot(dest):
                _set_status(last_mirror=time.time())
        except Exception as e:  # noqa: BLE001 -- the mirror must never break local backups
            _set_status(mirror_error={"at": time.time(), "message": f"{type(e).__name__}: {e}"})
            log(f"mirror copy failed: {type(e).__name__}: {e}")
        pruned = prune_backups()
        _set_status(retention_error=None)
    log(f"backup ({reason}) -> {dest.name}" + (f"; pruned {len(pruned)} old" if pruned else ""))


def _snapshot_to(dest):
    """Copy the live DB to dest with the backup API: fsync'd, then renamed into place."""
    tmp = dest.with_suffix(".tmp")
    durability.backup(DB_PATH, tmp)
    os.replace(tmp, dest)


def recovery_candidates():
    """Local snapshots newest-first, then the mirror's latest and daily copies, then the pre-migrate snapshots
    (last resort: an older schema simply migrates again on the same start)."""
    found = list_backups()
    m = mirror_dir()
    if m and m.is_dir():
        found += [m / f"{pre}latest.db" for pre in SNAP_PREFIXES]
        found += _newest_first(f for pre in SNAP_PREFIXES for f in (m / "daily").glob(f"{pre}*.db"))
    found += list_premigrate()
    return [f for f in found if f.is_file()]


def migrate_legacy_db():
    """One-time rename data/baton.db or data/ticketing.db (+ -wal/-shm) -> data/lesto.db (TKT-15, TKT-99).

    Only for the default location: an explicit LESTO_DB/BATON_DB is used as given. Runs before
    recovery, so the live pre-rename DB is adopted instead of being mistaken for "missing" and
    restored from a snapshot. The -wal moves with its DB, so no committed write is lost."""
    if DB_PATH != DEFAULT_DB or DB_PATH.exists():
        return
    legacy = next((p for p in (DEFAULT_DB.with_name(n) for n in LEGACY_DB_NAMES) if p.exists()), None)
    if legacy is None:
        return
    for suffix in ("-wal", "-shm", ""):  # main file last: it's what marks completion
        old = Path(str(legacy) + suffix)
        if old.exists():
            os.replace(old, Path(str(DB_PATH) + suffix))
    log(f"renamed legacy database {legacy.name} -> {DB_PATH.name}")


def recover_if_needed():
    """On startup: if the live DB is missing/corrupt, restore the newest healthy backup. True if it restored."""
    if not DB_PATH.exists():
        if not recovery_candidates():
            return False  # genuinely fresh install
        log("database missing; restoring from backup")
    elif db_is_healthy(DB_PATH):
        return False
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        quarantine = DB_PATH.parent / f"corrupt-{stamp}"
        quarantine.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            f = Path(str(DB_PATH) + suffix)
            if f.exists():
                os.replace(f, quarantine / f.name)
        log(f"database failed integrity check; moved to {quarantine}")
    for b in recovery_candidates():
        if db_is_healthy(b):
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(b, DB_PATH)
            log(f"restored database from {b}")
            return True
    log("WARNING: no healthy backup found; starting with an empty database")
    return False


def backup_loop():
    while True:
        threading.Event().wait(BACKUP_INTERVAL)
        if SCHEMA_STATE.state == "pending":
            recheck_schema()
        if MIRROR_DIR and SCHEMA_STATE.serving and not _dirty.is_set():
            mirror_heartbeat()   # a backup below writes the owner record itself (TKT-113)
        backup_tick()


def backup_tick():
    """One scheduled snapshot when something changed. The snapshot and the dirty bookkeeping happen under the write
    lock (so "clean" means exactly "in a snapshot"); the mirror copy and pruning after it, outside, so a slow mirror
    folder never stalls a write, and a write made meanwhile stays dirty for the next tick (TKT-64, Rafael)."""
    if not _dirty.is_set():
        return
    _dirty.clear()
    after = []
    try:
        with _write_lock:
            since = BACKUP_STATUS["dirty_since"]
            make_backup(after=after)
            if BACKUP_STATUS["dirty_since"] == since:  # no write slipped in meanwhile
                _set_status(dirty_since=None)
    except Exception as e:  # noqa: BLE001
        _set_status(backup_error={"at": time.time(), "message": f"{type(e).__name__}: {e}"})
        log(f"backup failed: {e}")
        _dirty.set()
    run_after(after)


# ---------------------------------------------------------------- schema (ADR-0010 §4, TKT-68)

AUTO_MIGRATE = env("AUTO_MIGRATE", "1").strip().lower() not in ("0", "false", "no", "off")
FAILURE_BACKOFF = float(env("FAILURE_BACKOFF_SECONDS", "60"))
# Next to the SQLite file, which is what they guard: two data dirs naming one DB file still exclude each other.
# (For an external database DB_PATH is a placeholder in the data dir, so the flock guards the data dir: logs and
# exports. One server per database is the database-side lease, pgserver.Lease.)
# The directory is the *real* one (symlinks resolved, TKT-113): a DB named through a symlinked folder, or a symlink
# to the file itself, lands on the same lock as its plain path, so two servers can't each lock a different alias.
# (A hard link to the file in another folder is not caught: the lock is per directory, not per inode.)
LOCK_DIR = DB_PATH.resolve().parent
INSTANCE_LOCK = LOCK_DIR / "lesto.lock"            # held by the running server (one per database file / data dir)
MIGRATE_LOCK = LOCK_DIR / "lesto.migrate.lock"     # held while migrating (server start, lesto db upgrade)
# What startup found. Anything but "current" answers 503 everywhere except /api/health.
SCHEMA_STATE = migrations.SchemaState("unknown", reason="not checked yet")
RESTORED_AT_START = False  # step 3 restored a snapshot: settle_epoch rotates the epoch (ADR-0009 A.4)
STATE_FILE = DATA_DIR / sidecar.FILE  # {epoch, head_seq}: rollback detection for restores we can't see (A.4)
_state_lock = threading.Lock()


def write_state(reason):
    """Record the epoch and the event head in state.json (A.4): after every snapshot or export, at startup and at
    shutdown. Best effort: a sidecar that can't be written never breaks a snapshot; it is logged."""
    try:
        with _state_lock:  # one writer at a time, and the head is read under it, so the file never goes backwards
            with STORE.read(SYSTEM_CTX) as tx:
                epoch, head, instance = tx.meta.epoch(), tx.events.head(), tx.meta.instance_id()
            sidecar.write(STATE_FILE, epoch, head, instance)
    except Exception as e:  # noqa: BLE001
        log(f"WARNING: {STATE_FILE.name} not updated ({reason}): {_first_line(e)}")


def settle_epoch(restored):
    """ADR-0009 A.4 step 3, after the migration (an old snapshot has no meta table before it) and before the first
    request: rotate the event epoch when this start restored a snapshot, or when state.json shows the database
    went backwards (a restore behind the server's back), so cursors handed out before it get 410 cursor_expired.
    Then record the current state. Raises only on a database error (the caller's startup failure path)."""
    try:
        state = sidecar.read(STATE_FILE)
    except sidecar.Unreadable as e:
        log(f"WARNING: {e}; rollback detection skipped for this start (the file is rewritten now)")
        state = None
    with STORE.read(SYSTEM_CTX) as tx:
        epoch, head = tx.meta.epoch(), tx.events.head()
    reason = "restored from a snapshot" if restored else sidecar.rollback(state, epoch, head)
    if reason:
        with STORE.write(SYSTEM_CTX) as tx:
            log(f"{reason}: event epoch {tx.meta.epoch()} -> {tx.meta.rotate_epoch()}; event cursors from before "
                "it get 410 cursor_expired")
            # ADR-0017 amendment: sessions don't survive a restore. Same transaction, before the first request,
            # so a snapshot never brings back a session that was logged out or belongs to a user disabled since.
            ended = tx.sessions.delete_all()
            if ended:
                log(f"{reason}: {ended} login session(s) ended; everyone signs in again. Review users and tokens: "
                    "they are as they were when the snapshot was taken")
    write_state("startup")


def premigrate_export(from_revision):
    """Server database, before an upgrade (ADR-0010 §4 step 7): a JSON export, and a line for the operator. The
    export reads through today's repositories, which may not read an older schema; then only the line is left."""
    log(f"upgrading the database from {from_revision}: take a database snapshot first if you need a way back "
        "(pg_dump or your provider's snapshot); Lesto never restores a server database")
    try:
        make_export(f"premigrate-{from_revision}")
    except Exception as e:  # noqa: BLE001 -- best effort; the upgrade is transactional per revision
        log(f"WARNING: no pre-migrate JSON export ({type(e).__name__}: {e})")


def ensure_schema(auto_migrate=None):
    """Steps 5-8: adopt a pre-Alembic DB, compare with head, pre-flight, pre-migrate snapshot, upgrade.
    Raises migrations.MigrationFailed; the caller must not restore over it."""
    auto = AUTO_MIGRATE if auto_migrate is None else auto_migrate
    if EXTERNAL_DB:
        url = engines.postgres_url(DB_CONFIG).render_as_string(hide_password=False)
        return migrations.ensure_schema_postgres(STORE.engine, url, auto_migrate=auto, snapshot=premigrate_export,
                                                 log=log)
    state = migrations.ensure_schema(DB_PATH, auto_migrate=auto,
                                     snapshot=premigrate_snapshot, log=log, lock_path=MIGRATE_LOCK)
    # TKT-142: the Default's name-neutral description comes from revision 0002, for new and existing DBs alike.
    return state


def set_schema_state(state):
    global SCHEMA_STATE
    SCHEMA_STATE = state
    if not state.serving:
        log(f"database schema is {state.state}: {state.reason}; the API answers 503 until that is resolved")


def recheck_schema():
    """Pending (LESTO_AUTO_MIGRATE=0): has `lesto db upgrade` brought the DB to head? Read-only, no Alembic."""
    try:
        kind, rev = migrations.inspect_postgres(STORE.engine) if EXTERNAL_DB else migrations.inspect_sqlite(DB_PATH)
    except (Exception if EXTERNAL_DB else sqlite3.Error) as e:  # noqa: BLE001 -- a server database: retry next tick
        log(f"schema re-check failed: {e}")
        return
    if kind == "alembic" and rev == SCHEMA_STATE.head:
        try:
            settle_epoch(RESTORED_AT_START)  # A.4: before the first request this schema state lets through
        except Exception as e:  # noqa: BLE001 -- still 503; retried next tick
            log(f"schema re-check: epoch check failed: {_first_line(e)}")
            return
        set_schema_state(migrations.SchemaState("current", rev, rev))
        load_identity()
        log(f"database is at {rev} now; serving")


def init_db():
    """Startup steps 3 and 5-8 (the bind and the instance lock come first, in main): adopt a pre-rename file,
    integrity check + auto-restore, then the schema. Takes the startup snapshot only when serving."""
    global RESTORED_AT_START
    migrate_legacy_db()
    RESTORED_AT_START = recover_if_needed()
    set_schema_state(ensure_schema())
    if SCHEMA_STATE.serving:
        settle_epoch(RESTORED_AT_START)
    if SCHEMA_STATE.serving:
        load_identity()   # before the startup snapshot's mirror write needs it (TKT-113)
        make_backup("startup")
    return SCHEMA_STATE


def take_instance_lock():
    """Exclusive flock on <data dir>/lesto.lock for the life of the process (ADR-0010 §4 step 3, TKT-113): a
    second server on another port with the same DB stops here, before it can quarantine, restore or migrate.
    Returns the open file (keep it), or None if another process holds the lock. The OS drops it on any exit."""
    import fcntl
    INSTANCE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    fh = open(INSTANCE_LOCK, "a")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


# ---------------------------------------------------------------- server database (TKT-121; ADR-0010 §3, §4, §6)
#
# Startup after the bind, in its own thread while the port answers (health 200 {"ok": false}, 503 elsewhere):
# connect with backoff (1 s doubling to 30 s, forever) and run pgserver.server_checks (version >= 15, no
# transaction-mode pooler, durability warnings to the log and health), take the lease (another server holding it
# exits like a port clash), then the schema (adopt nothing, compare, pre-flight, pre-migrate export, upgrade).
# A refusal or a failed migration closes the socket and exits after LESTO_FAILURE_BACKOFF_SECONDS. Never a
# restore. While serving, external_loop checks the lease every LESTO_DB_LEASE_CHECK_SECONDS and after any pool
# error, re-checks a pending schema and takes the periodic JSON export.

LEASE = None
_lease_kick = threading.Event()  # set by a pool error or a write refused for a lost lease: check the lease now
# since: when startup first found it unreachable; reason: why, for health (unreachable_reason); starting: startup
# has not settled the schema yet (connecting, checking, migrating), shown in health so a long first migration such
# as 0003's index build doesn't read as "unknown" (TKT-122)
DB_STATUS = {"connected": False, "since": None, "reason": None, "warnings": [], "starting": True}


def external_health():
    """Health fields of a server database: reachability while startup connects, the lease, the pool and the
    durability warnings. Never a host, port, user, database name or password."""
    with _status_lock:
        st = dict(DB_STATUS)
    out = {"starting": True} if st["starting"] else {}
    if not st["connected"]:
        out["reachable"] = False
        if st["since"]:
            out["since"] = _iso(st["since"])
        if st["reason"]:
            out["reason"] = st["reason"]
    out["lease"] = LEASE.state if LEASE is not None else "none"
    out.update(engines.pool_status(STORE.engine))
    out["warnings"] = list(st["warnings"])
    return out


def _first_line(error):
    orig = getattr(error, "orig", None) or error
    text = str(orig).strip().splitlines()
    return f"{type(orig).__name__}: {text[0] if text else ''}".rstrip(": ")


AUTH_FAILED = "authentication failed"
BACKOFF_MAX = 30.0


def next_backoff(delay):
    """1 s doubling to 30 s, forever (ADR-0010 §6; the cap holds for refused logins too, §11 TKT-121 rulings)."""
    return min(delay * 2, BACKOFF_MAX)


def unreachable_reason(error):
    """Health's `reason` while startup can't connect: "authentication failed" when SQLSTATE 28P01/28000 or the
    driver's message says so (credentials not provisioned yet, or rotated), else "unreachable". Never the
    driver's text, which can name the host or the user."""
    orig = getattr(error, "orig", None) or error
    if getattr(orig, "sqlstate", None) in ("28P01", "28000") or AUTH_FAILED in str(orig).lower():
        return AUTH_FAILED
    return "unreachable"


def _connect_external():
    """Connect with backoff until the database answers; then the server checks and the lease. Returns
    (durability warnings, lease, taken). Raises pgserver.Refused."""
    delay, lease = 1.0, None
    while True:
        try:
            warnings = pgserver.server_checks(STORE.engine)
            if lease is None:
                lease = pgserver.Lease(STORE.engine, engines.lock_keys(STORE.engine)["lease"], log=log)
            return warnings, lease, lease.acquire(wait=LEASE_WAIT_SECONDS)
        except pgserver.Refused:
            raise
        except Exception as e:  # noqa: BLE001 -- unreachable: retry; anything else is the caller's
            if not engines.is_unavailable(e):
                raise
            reason = unreachable_reason(e)
            with _status_lock:
                DB_STATUS.update(since=DB_STATUS["since"] or time.time(), reason=reason)
            # One line per backoff step. For a refused login only the reason: the driver's text names the user.
            detail = reason if reason == AUTH_FAILED else _first_line(e)
            log(f"database unreachable ({detail}); retrying in {delay:g}s")
            time.sleep(delay)
            delay = next_backoff(delay)


def _export_if_dirty(reason="scheduled"):
    """The JSON export when something changed since the last one (backup_loop's bookkeeping)."""
    if not _dirty.is_set():
        return
    _dirty.clear()
    after = []
    try:
        with _write_lock:
            since = BACKUP_STATUS["dirty_since"]
            make_export(reason, after)
            if BACKUP_STATUS["dirty_since"] == since:  # no write slipped in meanwhile
                _set_status(dirty_since=None)
    except Exception as e:  # noqa: BLE001
        _set_status(backup_error={"at": time.time(), "message": f"{type(e).__name__}: {e}"})
        log(f"export failed: {_first_line(e)}")
        _dirty.set()
    run_after(after)   # the mirror copy, outside the write lock (TKT-64)


def external_loop():
    next_export = time.monotonic() + EXPORT_INTERVAL
    while True:
        _lease_kick.wait(LEASE_CHECK_SECONDS)
        _lease_kick.clear()
        LEASE.check()
        if SCHEMA_STATE.state == "pending":
            recheck_schema()
        if EXPORT_INTERVAL and time.monotonic() >= next_export:
            next_export = time.monotonic() + EXPORT_INTERVAL
            export_tick()


def export_tick():
    """One export tick on a server database: the export when something changed, else the mirror heartbeat, so an
    idle owner never looks silent to a second instance (TKT-113; no exports, LESTO_EXPORT_MINUTES=0: no mirror)."""
    if not EXPORT_INTERVAL:
        return
    if _dirty.is_set():
        _export_if_dirty()
    elif MIRROR_DIR and SCHEMA_STATE.serving:
        mirror_heartbeat()


def external_startup(fatal):
    """Startup steps 3 and 5-8 on a server database; fatal(code, line) stops the server."""
    global LEASE
    backoff = f"Exiting in {FAILURE_BACKOFF:g}s."
    try:
        warnings, lease, taken = _connect_external()
        if not taken:
            return fatal(1, f"another {NAME} server holds this database's lease (one server per database); "
                            f"touching nothing. {backoff}")
        LEASE = lease
        with _status_lock:
            DB_STATUS.update(connected=True, since=None, reason=None, warnings=list(warnings))
        for warning in warnings:
            log(f"WARNING: {warning}")
        STORE.on_unavailable = _lease_kick.set
        state = ensure_schema()
        if state.serving:  # A.4: rollback detection (a pg_restore behind our back), before the first request
            settle_epoch(False)
        with _status_lock:
            DB_STATUS["starting"] = False  # first: health never shows ok with "starting"
        set_schema_state(state)
        if state.serving:
            load_identity()   # before the startup export's mirror write needs it (TKT-113)
    except pgserver.Refused as e:
        return fatal(2, f"database refused: {e}. {backoff}")
    except migrations.MigrationFailed as e:
        log(f"database migration failed: {e}\n{traceback.format_exc().rstrip()}")
        return fatal(1, f"not serving; the database is unchanged at {e.from_revision or 'empty'}. {backoff}")
    except Exception as e:  # noqa: BLE001
        if engines.is_unavailable(e):
            log(f"database lost during startup ({_first_line(e)})")
        else:
            log(f"database startup failed:\n{traceback.format_exc().rstrip()}")
        return fatal(1, f"not serving. {backoff}")
    threading.Thread(target=external_loop, daemon=True, name="lesto-db").start()
    start_notifier()
    log(f"{NAME} {__version__} running at http://{HOST}:{PORT}  (db: {DB_CONFIG}, schema: {SCHEMA_STATE.state} "
        f"{SCHEMA_STATE.revision})")
    announce_accounts()
    if line := client_setting_line(HOST, PORT):
        log(line)
    if SCHEMA_STATE.serving and EXPORT_INTERVAL:
        mark_dirty()
        _export_if_dirty("startup")


def external_settings_summary():
    """One server.log line at startup on a server database (TKT-122, docs/operations/postgres.md): the operating
    settings in effect, so an operator or a support question starts from the log. Never a host, port, user,
    database name or password; only where the password came from."""
    opts = DB_CONFIG.options
    lock = ("set in the URL options" if "lock_timeout" in opts.get("options", "")
            else f"{engines.busy_timeout_ms() / 1000:g}s")
    export = (f"every {EXPORT_INTERVAL / 60:g} min to {EXPORTS_DIR}" if EXPORT_INTERVAL
              else "off (LESTO_EXPORT_MINUTES=0): take your own backups")
    return (f"PostgreSQL settings: sslmode={opts.get('sslmode', 'prefer (libpq default, local host)')}, "
            f"pool {DB_CONFIG.pool_size} (wait {DB_CONFIG.pool_timeout:g}s, recycle {DB_CONFIG.pool_recycle}s), "
            f"lock_timeout {lock}, lease check every {LEASE_CHECK_SECONDS:g}s, JSON export {export}, "
            f"mirror {'on' if MIRROR_DIR else 'off'}, "
            f"auto-migrate {'on' if AUTO_MIGRATE else 'off (LESTO_AUTO_MIGRATE=0)'}, "
            f"password from {DB_CONFIG.password_source or 'nowhere (none set)'}")


def stop_on_signals(httpd):
    """SIGTERM (launchd, systemd, bin/restart) and Ctrl-C stop the accept loop, and raise nothing into the code
    they interrupt (TKT-348): a handler that raises is lost when it lands inside Thread.start(), where Python
    turns the exception into RuntimeError('release unlocked lock') and socketserver logs it and serves on.

    The handler records the request and does nothing else (TKT-349): two attribute stores, no call, no system
    call, no lock, no log line. A Python handler runs on top of whatever the main thread is doing, including
    itself: with a call or a system call in it, a flood of signals nested it until RecursionError, which was then
    raised into the shutdown steps (seen on Python 3.10 on Linux; nothing but speed keeps the others from it).
    What wakes the accept loop is the byte Python's own C-level handler writes to the server's pipe
    (signal.set_wakeup_fd); that handler cannot nest. This Python one still can, in principle: it is too short
    to do so in practice, and harmless if it does (two attribute stores that give the same result however
    often and in whatever order they run, and no call). The caller then calls ignore_stop_signals() as the first
    step of its shutdown; once that step is done, the handler does not run again at all.

    SIGINT only when it is at Python's default, which raises KeyboardInterrupt at an arbitrary statement like
    the old SIGTERM handler; a SIGINT that is ignored (a background job of a non-interactive shell) stays
    ignored. Main thread only, as signal.signal is."""
    import signal

    def handler(signum, frame):
        if httpd.stop_signal is None:
            httpd.stop_signal = signum
            httpd._stop_requested = True

    httpd._wakes_on_signals = True   # before the next line: from then on the pipe is never closed
    signal.set_wakeup_fd(httpd._wake_w, warn_on_full_buffer=False)
    signal.signal(signal.SIGTERM, handler)
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, handler)


def ignore_stop_signals():
    """The first step of a shutdown (TKT-349): from here on SIGTERM and Ctrl-C are ignored by the kernel, so no
    handler runs any more. That makes two things true by construction and not by the handler's good behaviour:
    a second signal cannot interrupt a shutdown step (the snapshot, the export, the lease release), whatever
    their number; and a signal that arrives while Python exits, when it has put the default actions back for
    every signal that has a Python handler, does not kill the process: a stop that finished ends with exit
    status 0, not with a signal death (143 or 130 in a shell) that a script or a monitor reads as a failed stop.
    A signal that was ignored already stays so. Nothing is lost: the stop was asked for, and the only thing left
    to do with a second request is what is being done. A step that hangs is ended by the service manager's kill
    timeout or by `kill -9`, which is safe (docs/operating.md).

    A signal that is caught at the very moment its handler is replaced has no handler to run; Python reports that
    as an "ignored" OSError ("Signal 15 ignored due to race condition") with a traceback on stderr. That is
    exactly what is wanted here, so that one report is dropped; every other one goes where it went."""
    import signal
    report = sys.unraisablehook

    def quiet(unraisable):
        error = unraisable.exc_value
        if not (isinstance(error, OSError) and "ignored due to race condition" in str(error)):
            report(unraisable)

    sys.unraisablehook = quiet
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)


def serve_external(httpd, lock):
    """main() from the bind on, for a server database: serve at once, start up in a thread."""
    outcome = {}

    def fatal(code, line):
        outcome["code"] = code
        log(line)
        httpd.shutdown()  # serve_forever returns; the socket is closed below, then the back-off

    threading.Thread(target=external_startup, args=(fatal,), daemon=True, name="lesto-startup").start()
    log(f"{NAME} {__version__} listening at http://{HOST}:{PORT}  (db: {DB_CONFIG}); connecting to the database")
    log(external_settings_summary())
    stop_on_signals(httpd)
    try:
        httpd.serve_forever()
    finally:
        if "code" not in outcome:
            ignore_stop_signals()   # first: no signal reaches the steps below
        httpd.server_close()
        stop_notifier()
        if "code" in outcome:   # a failed start: the back-off ends at once on a stop signal, so they stay on for it
            httpd.backoff(FAILURE_BACKOFF)
            ignore_stop_signals()
        else:
            flush_token_uses_now(force=True)  # while the lease is still ours
            if SCHEMA_STATE.serving and EXPORT_INTERVAL:
                _export_if_dirty("shutdown")
        if "code" not in outcome and SCHEMA_STATE.serving:
            write_state("shutdown")  # A.4: the head at shutdown, so a later restore behind our back is seen
            if MIRROR_DIR:
                release_mirror()   # after the last export reached it (TKT-113)
        if LEASE is not None:
            LEASE.release()
        STORE.engine.dispose()
        lock.close()
    return outcome.get("code")


# ApiError (lesto/api/errors.py) is shared by both APIs: the frozen legacy /api reads only its status and message;
# v1 also reads its code, field and details, and v1_status where a rule answers differently there (ADR-0009 §12).


# Request size limits (TKT-54). One request can't fill memory or the disk, and bloat can't reach every snapshot
# and the mirror. Lengths are in characters; a body is checked against MAX_BODY_BYTES before it is read.
MAX_BODY_BYTES = 1024 * 1024
MAX_TEXT = 65536  # description, comment
MAX_LABEL = 64
MAX_LABELS = 50
FIELD_LIMITS = {"title": 300, "name": 200, "description": MAX_TEXT, "body": MAX_TEXT, "comment": MAX_TEXT,
                "path": 1024, "assignee": 100, "actor": 100, "author": 100, "created_by": 100, "to": MAX_LABEL}


def check_field_lengths(body):
    """400 if a top-level text field or a label in a write body is longer than its limit."""
    for field, limit in FIELD_LIMITS.items():
        value = body.get(field)
        if value is not None and len(str(value)) > limit:
            raise ApiError(400, f"{field} is too long ({len(str(value))} characters; at most {limit})")
    labels = body.get("labels")
    if isinstance(labels, str):
        labels = labels.split(",")
    if isinstance(labels, list):
        if len(labels) > MAX_LABELS:
            raise ApiError(400, f"too many labels ({len(labels)}; at most {MAX_LABELS})")
        for label in labels:
            if len(str(label).strip()) > MAX_LABEL:
                raise ApiError(400, f"label '{str(label).strip()[:20]}...' is too long (at most {MAX_LABEL} characters)")


# ---------------------------------------------------------------- serializers
# Handlers and serializers reach the database only through `tx` (store.read() / store.write(ctx)) and its
# repositories (lesto/storage/repos/). Nothing in this file writes SQL or imports SQLAlchemy (TKT-118).

@functools.lru_cache(maxsize=512)
def parse_statuses(text):
    return tuple(json.loads(text))


def project_workflow(tx, project_id):
    return tx.workflows.for_project(project_id)


def project_statuses(tx, project_id):
    return parse_statuses(project_workflow(tx, project_id)["statuses"])


def status_of_kind(statuses, kind):
    return next((s for s in statuses if s["kind"] == kind), None)


def finished_ids(statuses):
    return {s["id"] for s in statuses if s["kind"] in FINISHED_KINDS}


def project_dict(row, tx=None):
    d = {k: v for k, v in row.items() if k != "next_number"}
    d["archived"] = bool(d["archived"])
    if tx is not None:
        wf = project_workflow(tx, row["id"])
        statuses = parse_statuses(wf["statuses"])
        d["workflow"], d["statuses"] = wf["name"], list(statuses)
        counts = {s["id"]: 0 for s in statuses}
        for status, c in tx.tickets.status_counts(row["id"]):
            counts[status] = c
        d["counts"] = counts
        d["total"] = sum(counts.values())
        d["people"] = agent_names(d.get("path"))
    return d


def ticket_dict(row, project_key, tx=None, full=False, statuses=None, parents=None, blockers=None, stored=False):
    """A ticket as the API shows it. A page of tickets passes `parents` ({id: number}) and `blockers` ({id: [...]})
    fetched in one query each, instead of two queries per ticket. stored: comment authors and history actors as
    stored, for the export (legacy_rows)."""
    d = dict(row)
    d["key"] = f"{project_key}-{row['number']}"
    d["project"] = project_key
    d["release"] = d.pop("release_name", "") or None
    d["labels"] = decode_labels(row["labels"])
    if statuses is None and tx is not None:
        statuses = project_statuses(tx, row["project_id"])
    st = next((s for s in statuses or () if s["id"] == row["status"]), None)
    d["status_label"], d["status_kind"] = st["label"] if st else row["status"], st["kind"] if st else None
    if tx is not None and row["parent_id"]:
        n = (parents if parents is not None else tx.tickets.numbers([row["parent_id"]])).get(row["parent_id"])
        d["parent"] = f"{project_key}-{n}" if n is not None else None
    else:
        d["parent"] = None
    if tx is not None:
        bl = blockers.get(row["id"], []) if blockers is not None else tx.links.blockers(row["id"])
        d["blocked_by"] = [f"{b['pk']}-{b['n']}" for b in bl]
        # blocked while any blocker is not finished yet (TKT-12)
        d["blocked"] = any(b["st"] not in finished_ids(parse_statuses(b["statuses"])) for b in bl)
    if full and tx is not None:
        d["comments"] = legacy_rows(tx.comments.list(row["id"]), "author", "author_principal", stored)
        d["history"] = legacy_rows(tx.history.list(row["id"]), "actor", "actor_principal", stored)
        d["blocks"] = tx.links.blocks(row["id"])
        d["children"] = [f"{project_key}-{n}" for n in tx.tickets.children_numbers(row["id"])]
    return d


# ---------------------------------------------------------------- Telegram notifications (TKT-231)
# People who own a project get a Telegram message about its tickets (lesto/notify/). The bot token is read from
# the file LESTO_TELEGRAM_TOKEN_FILE names (relative to the data dir), a private file like the database password
# file; it is kept only in memory, never in the database, a log line or a response. Without the setting, or
# without the file, the server runs as ever and sends nothing. The worker thread starts after the bind, the
# instance lock and the schema check (start_notifier), reads the change feed and never touches a ticket write.

def _telegram_token_file():
    v = (env("TELEGRAM_TOKEN_FILE") or "").strip()
    if not v:
        return None
    p = Path(v).expanduser()
    return p if p.is_absolute() else DATA_DIR / p


TELEGRAM_TOKEN_FILE = _telegram_token_file()
NOTIFY_POLL_SECONDS = max(0.05, float(env("NOTIFY_POLL_SECONDS", str(notify_worker.POLL_SECONDS))))
TELEGRAM_TOKEN = None       # set by load_telegram_settings(), in memory only
TELEGRAM_API_BASE = telegram_api.API_BASE
NOTIFIER = None
_notify_stop = threading.Event()
_notify_thread = None


def load_telegram_settings():
    """Read the token file and the API base override, before the bind. Returns a problem line (the server then
    refuses to start, like for an exposed database password file), or None. Never quotes the token."""
    global TELEGRAM_TOKEN, TELEGRAM_API_BASE
    try:
        TELEGRAM_API_BASE = telegram_api.resolve_api_base(env("TELEGRAM_API_BASE"))
    except ValueError as e:
        return f"LESTO_TELEGRAM_API_BASE: {e}"
    if TELEGRAM_TOKEN_FILE is None:
        return None
    try:
        TELEGRAM_TOKEN = telegram_api.load_token(TELEGRAM_TOKEN_FILE)
    except telegram_api.TokenFileError as e:
        return f"Telegram token file: {e}"
    return None


def notifications_line():
    """The startup line that says whether Telegram notifications run."""
    if TELEGRAM_TOKEN_FILE is None:
        return None
    if TELEGRAM_TOKEN is None:
        return f"telegram notifications off: no token file ({TELEGRAM_TOKEN_FILE})"
    link = PUBLIC_URL or "off (LESTO_PUBLIC_URL is not set)"
    test = "" if TELEGRAM_API_BASE == telegram_api.API_BASE else f", TEST receiver {TELEGRAM_API_BASE}"
    return f"telegram notifications on (token file {TELEGRAM_TOKEN_FILE}, board link {link}{test})"


def _notifier_active():
    """The worker reads and writes only while the database is serving and ours (as flush_token_uses_now)."""
    return SCHEMA_STATE.serving and not (EXTERNAL_DB and (not DB_STATUS["connected"] or
                                                          (LEASE is not None and LEASE.state == "lost")))


def start_notifier():
    """Start the delivery thread, once, after the schema check. Nothing without a token."""
    global NOTIFIER, _notify_thread
    line = notifications_line()
    if line:
        log(line)
    if TELEGRAM_TOKEN is None or _notify_thread is not None:
        return
    notify_worker.POLL_SECONDS = NOTIFY_POLL_SECONDS
    NOTIFIER = notify_worker.Notifier(STORE, TELEGRAM_TOKEN, api_base=TELEGRAM_API_BASE, base_url=PUBLIC_URL,
                                      log=log, active=_notifier_active, on_commit=mark_dirty)
    _notify_thread = threading.Thread(target=NOTIFIER.run, args=(_notify_stop,), daemon=True, name="lesto-notify")
    _notify_thread.start()


def stop_notifier():
    """Ask the delivery thread to stop and give it a moment: a send in flight is at worst repeated once after
    the restart, never lost (the cursor moves only after Telegram answered)."""
    _notify_stop.set()
    if _notify_thread is not None:
        _notify_thread.join(timeout=3)


def send_test_message(person):
    """One real message to a person through the sender (`lesto person test`): (ok, detail)."""
    if TELEGRAM_TOKEN is None:
        return False, "no Telegram token: set LESTO_TELEGRAM_TOKEN_FILE and restart"
    text = f"{NAME}: test message for {person['name']}. Notifications reach this chat."
    if PUBLIC_URL:
        text += f"\n{PUBLIC_URL}/"
    result = telegram_api.send(TELEGRAM_TOKEN, person["chat_id"], text, api_base=TELEGRAM_API_BASE)
    return result.ok, result.detail


# ---------------------------------------------------------------- the change feed (ADR-0009 §7, §9, A.5)
# Every write, legacy /api and v1 alike, appends its events in its own transaction (the transactional outbox) and
# bumps `version` on what it changed. Neither shows in a legacy response, which stays byte-identical. Subjects
# (E8): project KEY, ticket KEY-N (also for comment.created), workflow id, release KEY/name, label KEY/label.

def emit(ctx, tx, etype, subject_type, subject_key, data, ts, project=None, agent=None):
    tx.events.append(etype, subject_type, str(subject_key), data, ctx.request_id, ts, project=project,
                     actor_principal=ctx.principal, actor_agent=agent or None)


# ---- account.login_burst (TKT-248): the seam between the login throttle and the change feed.
# v1's _failed() reports each Burst of the throttle with LOGIN_BURSTS.report(kind, address, count, username=...,
# submitted=...)
# (lesto/accounts.py BurstReporter: capped, on its own thread). This is the write it makes.

def write_login_burst_event(event):
    """One `account.login_burst` in its own small transaction through the normal write path. Raises when the
    database is busy, unreachable or this server lost its lease: the reporter logs that and drops the event."""
    if EXTERNAL_DB and LEASE is not None and LEASE.state == "lost":
        raise StoreUnavailable("this server lost its database lease")
    ctx = RequestContext(principal="local", agent=None, request_id=new_request_id())
    with STORE.write(ctx, on_commit=mark_dirty) as tx:
        accounts.record_login_burst(tx, event, now())
        tx.meta.bump_revision()


LOGIN_BURSTS = accounts.BurstReporter(write_login_burst_event, lambda msg: log(msg), window=LOGIN_THROTTLE.window)


def attribution(principal, agent):
    """ADR-0009 §4: {"principal", "agent"}; rows from before tokens have no principal. The stored shape: event
    payloads hold it as is. A response adds `display` (shown_attribution)."""
    return {"principal": principal or None, "agent": agent or None}


# ---- who is shown (TKT-320, ADR-0017 "who is shown"): THE rule, for every response of the server.
# The principal is who authenticated (a user, a token's name, `local` without accounts). The agent is a label the
# client sends (`actor`): anyone holding a token can send any text there. What is shown depends on WHAT the
# principal is: a person's claim never stands alone; a service token (made by an admin for agents and scripts,
# belonging to no person) shows the agent it names, unless that name is a real user's or another token's.
# Computed when a response is built, never stored: old rows follow a changed rule.

TOKEN_FREE_PRINCIPAL = "local"


@dataclasses.dataclass(frozen=True)
class Names:
    """The principals of this instance, as name keys: every username, and every service token's name. A user's own
    token is not one: it acts as the user, and its name is a label its owner chose."""
    users: frozenset = frozenset()
    tokens: frozenset = frozenset()


def read_names(tx):
    """Names from two existing list reads, users and tokens (no query of its own, none per user). A token with no
    user_id is a service token; only those names are principals. (A token row's `principal` column is who CREATED
    the token, so it cannot tell the two apart.) A member who names a personal token "backend-developer"
    therefore changes nothing about how a service token's agent of that name is shown."""
    return Names(frozenset(accounts.name_key(u["username"]) for u in tx.users.list()),
                 frozenset(accounts.name_key(t["name"]) for t in tx.tokens.list() if t["user_id"] is None))


_shown = threading.local()  # .names: the Names of the request this thread is answering, read at most once


def forget_names():
    """At the start and at the end of every request (Handler._serve): the next one reads the names again, and no
    thread keeps a set from a request it has finished."""
    _shown.names = None


def current_names():
    """The Names for the request being answered, read on first use and kept for the rest of the request: in the
    transaction the request has open (STORE.current(); the serializers are not handed it), so no second
    connection is taken; in a short read of its own only when none is open. Never asked for on an instance whose
    rows are all by `local`."""
    names = getattr(_shown, "names", None)
    if names is None:
        tx = STORE.current()
        if tx is not None:
            names = read_names(tx)
        else:
            with STORE.read(SYSTEM_CTX) as own:
                names = read_names(own)
        _shown.names = names
    return names


def _claim_text(agent):
    """The claimed name as one line of visible text: no line break, control or invisible formatting character
    (a right-to-left override, a zero-width space) reaches the text a reader takes for a name."""
    visible = "".join(" " if ch.isspace() else ch for ch in str(agent)
                      if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf"))
    return " ".join(visible.split())


def who_is_shown(principal, agent, names=None):
    """(display, service) for a stored (principal, agent):
    - no principal (rows from before tokens): the agent
    - principal `local` (token-free: nobody to impersonate): the agent, else "local"; exactly as before accounts
    - no agent, or the agent is the principal's own name (case ignored): the principal
    - the principal is a user (a login, or that user's own token): "<user> via <agent>", the person always first
    - the principal is a service token: the agent alone, as on a board without accounts; but "<token> via <agent>"
      when the agent is the name of a user or of another token, so a shared token cannot show as a person
    `service` is true for a service token's row, whatever it claims: it comes from the principal alone.
    names: the instance's Names; None (nobody could say what the principal is) takes the careful reading, the
    principal first and no service mark."""
    principal, agent = principal or None, agent or None
    if principal is None:
        return agent, False
    if principal == TOKEN_FREE_PRINCIPAL:
        return agent or TOKEN_FREE_PRINCIPAL, False
    key = accounts.name_key(principal)
    service = names is not None and key not in names.users
    claim = _claim_text(agent) if agent else ""
    claimed = accounts.name_key(claim)
    if not claim or claimed == key:
        return principal, service
    if service and claimed not in names.users and claimed not in names.tokens:
        return claim, True
    return f"{principal} via {claim}", service


def display_name(principal, agent, names=None):
    return who_is_shown(principal, agent, names)[0]


def _names_for(principal):
    """The request's Names when the rule needs them (a real principal), else nothing is read."""
    return current_names() if principal and principal != TOKEN_FREE_PRINCIPAL else None


def shown_attribution(principal, agent, names=None):
    """An attribution as a v1 response gives it: the stored pair, `display` and `service`."""
    display, service = who_is_shown(principal, agent, names or _names_for(principal))
    return {**attribution(principal, agent), "display": display, "service": service}


def with_display(stored):
    """A stored attribution ({"principal", "agent"}, as an event holds it) for a response; None stays None."""
    if not isinstance(stored, dict):
        return stored
    return shown_attribution(stored.get("principal"), stored.get("agent"))


def legacy_name(principal, claim, names=None):
    """The `author` / `actor` text of the frozen legacy /api. The claim as stored, untouched, for a row without a
    principal or by `local` (byte-identical to before) and for a service token that names nobody; else the shown
    name: the agent a service token names (what this API always gave), "<user> via <agent>" for a person."""
    if not principal or principal == TOKEN_FREE_PRINCIPAL:
        return claim
    display, service = who_is_shown(principal, claim, names or _names_for(principal))
    return claim if service and not claim else display


def legacy_rows(rows, name, principal, stored=False):
    """Repository rows as the legacy /api lists them: `name` (author, actor) by legacy_name(), and the principal
    column, which that API never had, left out. stored: the claim as it is stored (the JSON export, a document of
    the data: its bytes are the same as before)."""
    out = []
    for r in rows:
        d = dict(r)
        who = d.pop(principal)
        if not stored:
            d[name] = legacy_name(who, d[name])
        out.append(d)
    return out


def ticket_summary(row, project_key):
    """data.ticket of an event (§9): enough for a bot to post without a second request. created_by (TKT-231) is
    the creator's agent text, as tickets store it; events from before it was added don't have the field."""
    return {"key": f"{project_key}-{row['number']}", "title": row["title"], "status": row["status"],
            "type": row["type"], "priority": row["priority"], "assignee": row["assignee"] or None,
            "created_by": row["created_by"] or None}


def project_ref(p):
    return {"key": p["key"], "name": p["name"]}


def workflow_ref(wf):
    return {"id": wf["id"], "name": wf["name"]}


def comment_v1(cid, ticket_key, principal, author, body, created_at):
    return {"id": cid, "ticket": ticket_key, "author": attribution(principal, author), "body": body,
            "created_at": created_at}


def add_ticket_comment(ctx, tx, project, row, author, text, ts):
    """A comment, its comment.created event (subject: the ticket, E8); returns the v1 comment."""
    cid = tx.comments.add(row["id"], author, text, ts, ctx.principal)
    key = f"{project['key']}-{row['number']}"
    comment = comment_v1(cid, key, ctx.principal, author, text, ts)
    emit(ctx, tx, "comment.created", "ticket", key, {"ticket": ticket_summary(row, project["key"]),
                                                   "comment": comment}, ts, project["key"], author)
    return comment


def _ticket_key_order(key):
    pk, _, n = key.rpartition("-")
    return pk, int(n) if n.isdigit() else 0


# ---------------------------------------------------------------- helpers

def normalize_status(value, statuses):
    """The status id for what the caller wrote: an id, a label, or a common alias, in this project's workflow."""
    if value is None:
        return None
    slug = lambda x: str(x).strip().lower().replace("-", "_").replace(" ", "_")
    v = slug(value)
    ids = [s["id"] for s in statuses]
    if v in ids:  # before aliases: a workflow's own "to_do" must not turn into Default's backlog
        return v
    by_label = next((s["id"] for s in statuses if slug(s["label"]) == v), None)
    if by_label:
        return by_label
    aliases = {"todo": "backlog", "to_do": "backlog", "inprogress": "in_progress", "wip": "in_progress",
               "review": "in_review", "inreview": "in_review", "test": "in_test", "testing": "in_test",
               "qa": "in_test", "intest": "in_test", "release": "released", "shipped": "released"}
    v = aliases.get(v, v)
    if v not in ids:
        raise ApiError(400, f"invalid status '{value}'. Valid: {', '.join(ids)}")
    return v


def check_enum(value, allowed, name):
    v = str(value).strip().lower()
    if v not in allowed:
        raise ApiError(400, f"invalid {name} '{value}'. Valid: {', '.join(allowed)}")
    return v


def get_project(tx, key):
    row = tx.projects.get_by_key(key)
    if not row:
        raise ApiError(404, f"project '{key}' not found")
    return row


def parse_ticket_key(key):
    m = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*)-(\d+)", key.strip())
    if not m:
        raise ApiError(400, f"invalid ticket key '{key}' (expected e.g. LL-12)")
    return m.group(1).upper(), int(m.group(2))


def get_ticket(tx, key):
    pkey, num = parse_ticket_key(key)
    project = get_project(tx, pkey)
    row = tx.tickets.get(project["id"], num)
    if not row:
        raise ApiError(404, f"ticket '{key}' not found")
    return project, row


def resolve_parent(tx, project, parent):
    if not parent:
        return None
    _, row = get_ticket(tx, parent)
    if row["project_id"] != project["id"]:
        raise ApiError(400, "parent must be in the same project")
    return row["id"]


def parse_keys(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        raise ApiError(400, "blocked_by must be a list of ticket keys or a comma-separated string")
    return [str(v).strip() for v in value if str(v).strip()]


def set_blockers(tx, row, keys, actor, ts, principal=None):
    """Replace the tickets blocking `row` (any project). Rejects self-links and cycles (v1: 409 cycle).
    Returns (old keys, new keys), both sorted, when the list changed; None when it didn't."""
    new_ids = {}
    for k in parse_keys(keys):
        bp, b = get_ticket(tx, k)
        if b["id"] == row["id"]:
            raise ApiError(400, "a ticket cannot block itself", code="cycle", v1_status=409)
        new_ids[b["id"]] = f"{bp['key']}-{b['number']}"
    # cycle check: row must not (transitively) block any new blocker
    for bid, bkey in new_ids.items():
        seen, todo = set(), [bid]
        while todo:
            cur = todo.pop()
            if cur == row["id"]:
                raise ApiError(400, f"{bkey} is already (indirectly) blocked by this ticket; that would be a cycle",
                               code="cycle", v1_status=409)
            if cur in seen:
                continue
            seen.add(cur)
            todo += tx.links.blocker_ids(cur)
    old = tx.links.blocker_keys(row["id"])
    if set(old) == set(new_ids):
        return None
    tx.links.replace_blockers(row["id"], list(new_ids), ts)
    tx.history.add(row["id"], "blocked_by", ", ".join(sorted(old.values())) or None,
                   ", ".join(sorted(new_ids.values())) or "(none)", actor, ts, principal)
    return sorted(old.values()), sorted(new_ids.values())


def end_position(tx, project_id, status):
    return tx.tickets.end_position(project_id, status)


def ensure_release(tx, project, name, actor, ts, at=None, principal=None):
    """Release name as stored on tickets; registers the release the first time it's used.
    `at` (ISO UTC time) backdates a new release, e.g. when backfilling releases for old tickets (TKT-34)."""
    name = str(name or "").strip()
    if not name:
        return ""
    if len(name) > 60:
        raise ApiError(400, "release name must be at most 60 characters", code="validation_failed", field="name",
                       details=[{"field": "name", "code": "too_long", "message": "at most 60 characters"}])
    if at is not None:
        at = str(at)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", at) or at > ts:
            raise ApiError(400, "release_at must be a past UTC time like 2026-11-04T18:00:00Z")
    tx.releases.register(project["id"], name, actor, at or ts, principal)
    return name


def default_release_name(tx, project):
    base = time.strftime("%Y-%m-%d")
    name, n = base, 1
    while tx.releases.exists(project["id"], name):
        n += 1
        name = f"{base}.{n}"
    return name


_people_cache = {}
_AGENT_NAME = re.compile(r"Your name is \*\*([^*\n]{1,40})\*\*(?:\s*\(([^)\n]{1,30})\))?")
_DESC_NAME = re.compile(r"^description:\s*([A-Z][\w'-]{0,30})\s+[—-]\s", re.M)
_LOOK = re.compile(r"^look:\s*(masculine|feminine|neutral)\s*$", re.M | re.I)


def agent_names(path):
    """A project's agents (TKT-26), from the Claude Code agent files in <project path>/.claude/agents/*.md:
    {"senior-developer-a": {"name": "Jennifer", "alias": "Dev A", "look": "feminine"}}. The name comes from
    "Your name is **Jennifer** (Dev A)" or a description starting "Jennifer — "; alias and look (a
    `look: masculine|feminine|neutral` frontmatter line) are optional. Ticket assignees stay role names.
    No path, or a relative one, means no agents (TKT-177)."""
    path = str(path or "").strip()
    if not path:  # TKT-177: Path("") is the server's own working directory, i.e. Lesto's own agent crew
        return {}
    root = Path(path).expanduser()
    if not root.is_absolute():  # likewise: a relative path would resolve against the server's cwd
        return {}
    d = root / ".claude" / "agents"
    try:
        files = sorted(d.glob("*.md"))[:200]
        stamp = tuple((f.name, f.stat().st_mtime_ns) for f in files)
    except OSError:
        return {}
    hit = _people_cache.get(str(d))
    if hit and hit[0] == stamp:
        return hit[1]
    agents = {}
    for f in files:
        try:
            text = f.read_text(errors="replace")[:65536]
        except OSError:
            continue
        slug = re.search(r"^name:\s*([\w.-]+)\s*$", text, re.M)
        m = _AGENT_NAME.search(text)
        name = m.group(1).strip() if m else (_DESC_NAME.search(text) or [None, None])[1]
        if not (slug and name):
            continue
        a = {"name": name}
        if m and m.group(2):
            a["alias"] = m.group(2).strip()
        look = _LOOK.search(text.split("\n---", 1)[0])
        if look:
            a["look"] = look.group(1).lower()
        agents[slug.group(1)] = a
    _people_cache[str(d)] = (stamp, agents)
    return agents


def release_dicts(tx, project):
    released = status_of_kind(project_statuses(tx, project["id"]), "released")
    return tx.releases.list(project["id"], released["id"] if released else "")


def labels_json(value, tx=None, project_id=None, ticket_id=None):
    """Labels as stored. With a project, labels match case-insensitively (TKT-21): a new label takes the
    spelling already used in the project (the most common one), and per-ticket duplicates collapse."""
    if isinstance(value, str):
        value = [s.strip() for s in value.split(",")]
    if not isinstance(value, list):
        raise ApiError(400, "labels must be a list or comma-separated string")
    labels = [str(s).strip() for s in value if str(s).strip()]
    canon = tx.labels.spellings(project_id, ticket_id) if tx is not None else {}
    out, seen = [], set()
    for l in labels:
        l = canon.get(l.lower(), l)
        if l.lower() not in seen:
            seen.add(l.lower())
            out.append(l)
    return encode_labels(out)


# ---------------------------------------------------------------- handlers: fn(ctx, tx, q, body, *path groups)

def list_projects(ctx, tx, q, body):
    include_archived = q.get("archived", ["0"])[0] in ("1", "true")
    return [project_dict(r, tx) for r in tx.projects.list(include_archived)]


def create_project(ctx, tx, q, body):
    key = str(body.get("key", "")).strip().upper()
    name = str(body.get("name", "")).strip()
    if not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", key):
        raise ApiError(400, "key must be 2-10 chars, letters/digits, starting with a letter (e.g. LL)")
    if not name:
        raise ApiError(400, "name is required")
    if body.get("path"):  # the field rule (ADR-0009 A.1): the server reads its own disk there
        api_v1.require_admin_field(ctx, "path")
    check_new_project_key(tx, key)
    wf = find_workflow(tx, body["workflow"]) if body.get("workflow") else builtin_workflow(tx)
    insert_project(ctx, tx, key, name, str(body.get("description", "")), str(body.get("path", "")), wf,
                   str(body.get("actor") or ""))
    return project_dict(get_project(tx, key), tx)


def check_new_project_key(tx, key):
    """The create-time key rule of both create routes (ADR-0009 A.5, E17; TKT-172): a deleted project's key is never
    reused (checked first), then no live project has it. One ApiError for both: v1 renders the envelope with the
    `retired` detail, legacy only the message, `{"error": "..."}`. Not part of insert_project: other paths insert
    projects, and this is a rule of creating one."""
    if tx.projects.is_retired(key):
        raise ApiError(409, f"project key '{key}' belonged to a deleted project and can't be reused",
                       code="already_exists", field="key",
                       details=[api_detail("key", "retired", "the key of a deleted project is retired")])
    if tx.projects.key_exists(key):
        raise ApiError(409, f"project '{key}' already exists", code="already_exists", field="key")


def insert_project(ctx, tx, key, name, description, path, wf, actor):
    """The shared write of a new project: the row, workflow access, project.created."""
    ts = now()
    pid = tx.projects.create(key, name, description, path, ts, wf["id"])
    if wf["visibility"] == "selected":  # choosing a restricted workflow at creation is what grants the new project access
        tx.workflows.grant(wf["id"], [pid])
    emit(ctx, tx, "project.created", "project", key, {"project": {"key": key, "name": name}}, ts, key, actor)
    return pid


def show_project(ctx, tx, q, body, key):
    return project_dict(get_project(tx, key), tx)


def update_project(ctx, tx, q, body, key):
    p = get_project(tx, key)
    fields = {}
    for f in ("name", "description", "path"):
        if f in body:
            fields[f] = str(body[f])
    if "archived" in body:
        fields["archived"] = bool(body["archived"])
    if "path" in fields and fields["path"] != p["path"]:
        api_v1.require_admin_field(ctx, "path")
    if fields:  # legacy: any given field rewrites updated_at, even with the same value
        apply_project_update(ctx, tx, p, fields, str(body.get("actor") or ""), legacy=True)
    return project_dict(get_project(tx, key), tx)


def apply_project_update(ctx, tx, p, fields, actor, legacy=False):
    """The shared write of a project edit: the row, then project.updated and a version bump when a field really
    changed (path and description as {changed: true}). Returns the changes. v1 writes nothing for a no-op."""
    changes = {}
    for f, v in fields.items():
        old = bool(p[f]) if f == "archived" else p[f]
        if old != v:
            changes[f] = {"changed": True} if f in ("path", "description") else {"old": old, "new": v}
    if not changes and not legacy:
        return changes
    ts = now()
    tx.projects.update(p["id"], dict(fields, updated_at=ts))
    if changes:
        tx.versions.bump("projects", p["id"])
        name = fields.get("name", p["name"])
        emit(ctx, tx, "project.updated", "project", p["key"], {"project": {"key": p["key"], "name": name},
                                                              "changes": changes}, ts, p["key"], actor)
    return changes


def delete_project(ctx, tx, q, body, key):
    p = get_project(tx, key)
    remove_project(ctx, tx, p, q.get("actor", [""])[0])
    return {"deleted": p["key"]}


def remove_project(ctx, tx, p, actor):
    """The shared delete: one project.deleted with the ticket count (no per-ticket events), then the row; the
    key is retired (A.5)."""
    ts = now()
    count = sum(c for _, c in tx.tickets.status_counts(p["id"]))
    emit(ctx, tx, "project.deleted", "project", p["key"], {"project": project_ref(p), "ticket_count": count}, ts,
         p["key"], actor)
    tx.projects.delete(p["id"], ts)


# ---------------------------------------------------------------- workflows (TKT-35)

def builtin_workflow(tx):
    return tx.workflows.builtin()


def find_workflow(tx, ref):
    """A workflow by id or by name."""
    ref = str(ref if ref is not None else "").strip()
    row = None
    if ref.isdigit():
        row = tx.workflows.get_by_id(int(ref))
    row = row or tx.workflows.get_by_name(ref)
    if not row:
        raise ApiError(404, f"workflow '{ref}' not found")
    return row


def workflow_projects(tx, wid):
    """Keys of the projects using this workflow, archived ones included."""
    return tx.projects.keys_using_workflow(wid)


def workflow_visible(tx, wf, project_id):
    return wf["visibility"] == "all" or tx.workflows.has_access(wf["id"], project_id)


def workflow_dict(tx, row):
    usage = tx.workflows.usage(row["id"])
    return {"id": row["id"], "name": row["name"], "description": row["description"],
            "statuses": list(parse_statuses(row["statuses"])), "visibility": row["visibility"],
            "builtin": bool(row["builtin"]), "used_by": workflow_projects(tx, row["id"]), "usage": usage,
            "projects": tx.workflows.access_keys(row["id"])}


def validate_statuses(raw, existing=()):
    """Clean a status list from the editor. A status keeps its id if it already has one in this workflow, so
    renaming it never touches tickets; a new one gets an id made from its label."""
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_STATUSES:
        raise ApiError(400, f"a workflow needs 2 to {MAX_STATUSES} statuses")
    known, out, labels, taken = {s["id"] for s in existing}, [], set(), set()
    for item in raw:
        if not isinstance(item, dict):
            raise ApiError(400, "each status must be an object with a label")
        label = str(item.get("label") or "").strip()
        if not label or len(label) > 30:
            raise ApiError(400, "each status needs a label of at most 30 characters")
        if label.lower() in labels:
            raise ApiError(400, f"two statuses are called '{label}'")
        labels.add(label.lower())
        kind = check_enum(item.get("kind") or "waiting", STATUS_KINDS, "status kind")
        color = str(item.get("color") or "#6f6d68").strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ApiError(400, f"invalid color '{color}' (expected e.g. #ffb224)")
        sid = str(item.get("id") or "")
        keep = sid in known and sid not in taken
        taken.update([sid] if keep else [])
        out.append({"id": sid if keep else None, "label": label, "color": color, "kind": kind})
    for s in out:
        if not s["id"]:
            base = re.sub(r"[^a-z0-9]+", "_", s["label"].lower()).strip("_") or "status"
            sid, n = base, 1
            while sid in taken:
                n += 1
                sid = f"{base}_{n}"
            s["id"] = sid
            taken.add(sid)
    kinds = [s["kind"] for s in out]
    if not any(k in FINISHED_KINDS for k in kinds):
        raise ApiError(400, "a workflow needs at least one finished status")
    if kinds[0] in FINISHED_KINDS:
        raise ApiError(400, "new tickets start in the first status, so it cannot be a finished one")
    if kinds.count("ready") > 1 or kinds.count("released") > 1:
        raise ApiError(400, "a workflow can have only one 'ready to release' and one 'released' status")
    if ("ready" in kinds) != ("released" in kinds):
        raise ApiError(400, "a release step needs both a 'ready to release' and a 'released' status")
    if "ready" in kinds and kinds.index("ready") > kinds.index("released"):
        raise ApiError(400, "'ready to release' must come before 'released'")
    return out


def clean_workflow_name(tx, value, own_id=None):
    name = str(value or "").strip()
    if not name or len(name) > 40:
        raise ApiError(400, "workflow name is required, at most 40 characters")
    if tx.workflows.name_taken(name, own_id):
        raise ApiError(409, f"a workflow called '{name}' already exists", code="already_exists", field="name")
    return name


def set_workflow_access(tx, wid, visibility, keys):
    """Who may see a workflow. Hiding it from a project that is using it is refused: move that project first."""
    visibility = check_enum(visibility, ("all", "selected"), "visibility")
    if not isinstance(keys, list):
        raise ApiError(400, "projects must be a list of project keys")
    projects = [get_project(tx, str(k)) for k in keys] if visibility == "selected" else []
    allowed = {p["key"] for p in projects}
    stranded = [k for k in workflow_projects(tx, wid) if visibility == "selected" and k not in allowed]
    if stranded:
        raise ApiError(409, f"{', '.join(stranded)} uses this workflow; switch it to another before hiding this one "
                            "from it", code="conflict", field="projects")
    tx.workflows.revoke_all(wid)
    tx.workflows.grant(wid, [p["id"] for p in projects])
    tx.workflows.update(wid, {"visibility": visibility})


def remap_tickets(tx, projects, old_statuses, new_statuses, mapping, actor, ts, principal=None):
    """Move tickets out of statuses the new list doesn't have, as chosen in `mapping` {old id: new id}. Every
    affected status must be mapped, or nothing changes. Each move goes into the ticket's history, and its version
    goes up. Returns [(project, ticket row as it was, new status)] for the caller's ticket.moved events, which
    follow its own workflow.updated or project.workflow_changed (A.5)."""
    if not isinstance(mapping, dict):
        raise ApiError(400, "mapping must be an object of {old status: new status}")
    ids, labels = {s["id"] for s in new_statuses}, {s["id"]: s["label"] for s in old_statuses}
    moves, missing = [], {}
    for p in projects:
        for status, c in tx.tickets.status_counts(p["id"]):
            if status in ids:
                continue
            dest = mapping.get(status)
            if dest is None:
                missing[status] = missing.get(status, 0) + c
            else:  # an id or a label: the editor can point at a status that doesn't have an id yet
                moves.append((p, status, normalize_status(str(dest), new_statuses)))
    if missing:
        names = ", ".join(f"{labels.get(k, k)} ({n})" for k, n in missing.items())
        raise ApiError(409, f"choose where these tickets go: {names}")
    moved = []
    for p, old, dest in moves:
        rows = tx.tickets.in_status(p["id"], old)
        pos = end_position(tx, p["id"], dest)
        for i, r in enumerate(rows):
            tx.tickets.update(r["id"], {"status": dest, "position": pos + i, "updated_at": ts})
            tx.history.add(r["id"], "status", old, dest, actor, ts, principal)
            moved.append((p, r, dest))
    tx.versions.bump_many("tickets", [r["id"] for _, r, _ in moved])
    for p in {m[0]["id"]: m[0] for m in moves}.values():
        tx.projects.touch(p["id"], ts)
    return moved


def emit_remapped(ctx, tx, moved, actor, ts):
    """ticket.moved per remapped ticket, reason workflow_remap (A.5)."""
    for p, r, dest in moved:
        after = dict(r, status=dest)
        emit(ctx, tx, "ticket.moved", "ticket", f"{p['key']}-{r['number']}",
             {"ticket": ticket_summary(after, p["key"]), "from": r["status"], "to": dest, "reason": "workflow_remap"},
             ts, p["key"], actor)


def list_workflows(ctx, tx, q, body):
    """All workflows, or with ?project=KEY only the ones that project may see."""
    rows = tx.workflows.list()
    if "project" in q:
        pid = get_project(tx, q["project"][0])["id"]
        rows = [w for w in rows if workflow_visible(tx, w, pid)]
    return [workflow_dict(tx, w) for w in rows]


def create_workflow(ctx, tx, q, body):
    name, ts = clean_workflow_name(tx, body.get("name")), now()
    wid = tx.workflows.create(name, str(body.get("description", "")), validate_statuses(body.get("statuses")), ts)
    set_workflow_access(tx, wid, body.get("visibility") or "all", body.get("projects") or [])
    emit(ctx, tx, "workflow.created", "workflow", wid, {"workflow": {"id": wid, "name": name}}, ts,
         agent=str(body.get("actor") or ""))
    return workflow_dict(tx, find_workflow(tx, wid))


def editable_workflow(tx, wid):
    wf = find_workflow(tx, wid)
    if wf["builtin"]:
        raise ApiError(403, f"the {wf['name']} workflow is built in and can't be changed; duplicate it instead",
                       code="read_only", v1_status=409)
    return wf


def update_workflow(ctx, tx, q, body, wid):
    wf = editable_workflow(tx, wid)
    apply_workflow_update(ctx, tx, wf, body, str(body.get("actor", "")))
    return workflow_dict(tx, find_workflow(tx, wf["id"]))


def apply_workflow_update(ctx, tx, wf, body, actor):
    """The shared workflow edit: fields, remap, access; then workflow.updated (when something changed), the
    ticket.moved of each remapped ticket, and the version bump."""
    ts = now()
    before = workflow_dict(tx, wf)
    fields = {"updated_at": ts}
    if "name" in body:
        fields["name"] = clean_workflow_name(tx, body["name"], wf["id"])
    if "description" in body:
        fields["description"] = str(body["description"])
    moved = []
    if "statuses" in body:
        old = parse_statuses(wf["statuses"])
        new = validate_statuses(body["statuses"], old)
        users = tx.projects.using_workflow(wf["id"])
        moved = remap_tickets(tx, users, old, new, body.get("mapping") or {}, actor, ts, ctx.principal)
        fields["statuses"] = new
    tx.workflows.update(wf["id"], fields)
    if "visibility" in body or "projects" in body:
        set_workflow_access(tx, wf["id"], body.get("visibility") or wf["visibility"],
                            body["projects"] if "projects" in body else before["projects"])
    after = workflow_dict(tx, find_workflow(tx, wf["id"]))
    changes = {}
    for f in ("name", "visibility", "projects"):
        if before[f] != after[f]:
            changes[f] = {"old": before[f], "new": after[f]}
    for f in ("description", "statuses"):
        if before[f] != after[f]:
            changes[f] = {"changed": True}
    if changes:
        tx.versions.bump("workflows", wf["id"])
        emit(ctx, tx, "workflow.updated", "workflow", wf["id"], {"workflow": workflow_ref(after), "changes": changes},
             ts, agent=actor)
    emit_remapped(ctx, tx, moved, actor, ts)
    return changes


def delete_workflow(ctx, tx, q, body, wid):
    wf = editable_workflow(tx, wid)
    remove_workflow(ctx, tx, wf, q.get("actor", [""])[0])
    return {"deleted": wf["name"]}


def remove_workflow(ctx, tx, wf, actor):
    users = workflow_projects(tx, wf["id"])
    if users:
        raise ApiError(409, f"{', '.join(users)} uses this workflow; switch it to another first", code="in_use")
    tx.workflows.delete(wf["id"])
    emit(ctx, tx, "workflow.deleted", "workflow", wf["id"], {"workflow": workflow_ref(wf)}, now(), agent=actor)


def switch_project_workflow(ctx, tx, q, body, key):
    p = get_project(tx, key)
    wf = find_workflow(tx, body.get("workflow"))
    apply_workflow_switch(ctx, tx, p, wf, body.get("mapping") or {}, str(body.get("actor", "")))
    return project_dict(get_project(tx, key), tx)


def apply_workflow_switch(ctx, tx, p, wf, mapping, actor):
    """The shared switch: remap, the project row, project.workflow_changed, then ticket.moved per remapped ticket.
    A workflow the project may not use is legacy 403, v1 409 workflow_not_available (E10). Same workflow: no-op."""
    if wf["id"] == p["workflow_id"]:
        return False
    if not workflow_visible(tx, wf, p["id"]):
        raise ApiError(403, f"workflow '{wf['name']}' is not available to project {p['key']}",
                       code="workflow_not_available", v1_status=409, field="workflow")
    ts = now()
    previous = project_workflow(tx, p["id"])
    moved = remap_tickets(tx, [p], parse_statuses(previous["statuses"]), parse_statuses(wf["statuses"]),
                          mapping, actor, ts, ctx.principal)
    tx.projects.update(p["id"], {"workflow_id": wf["id"], "updated_at": ts})
    tx.versions.bump("projects", p["id"])
    emit(ctx, tx, "project.workflow_changed", "project", p["key"],
         {"project": project_ref(p), "workflow": workflow_ref(wf), "previous_workflow": workflow_ref(previous)},
         ts, p["key"], actor)
    emit_remapped(ctx, tx, moved, actor, ts)
    return True


def list_tickets(ctx, tx, q, body, key):
    p = get_project(tx, key)
    statuses = project_statuses(tx, p["id"])
    sts = None
    if "status" in q:
        sts = [normalize_status(s, statuses) for v in q["status"] for s in v.split(",") if s]
    filters = {f: q[f][0] for f in ("type", "priority", "assignee") if f in q}
    rows = tx.tickets.list(p["id"], statuses=sts, labels=q.get("label", []),  # labels: all must match, any case
                           q=q["q"][0] if "q" in q else None, **filters)
    since = tx.tickets.status_since(p["id"])
    comments = tx.comments.stats(p["id"])  # TKT-29: count on cards
    parents = tx.tickets.numbers({r["parent_id"] for r in rows if r["parent_id"]})
    blockers = tx.links.blockers_of([r["id"] for r in rows])
    out = []
    for r in rows:
        d = ticket_dict(r, p["key"], tx, statuses=statuses, parents=parents, blockers=blockers)
        d["status_since"] = since.get(r["id"]) or r["created_at"]
        n, last = comments.get(r["id"], (0, None))
        d["comment_count"], d["last_comment_at"] = n, last
        out.append(d)
    return out


def board(ctx, tx, q, body, key):
    p = get_project(tx, key)
    tickets = list_tickets(ctx, tx, {}, {}, key)
    columns = [{"status": s["id"], "label": s["label"], "color": s["color"], "kind": s["kind"],
                "tickets": [t for t in tickets if t["status"] == s["id"]]}
               for s in project_statuses(tx, p["id"])]
    return {"project": project_dict(p, tx), "columns": columns, "releases": release_dicts(tx, p)}


def list_labels(ctx, tx, q, body, key):
    return tx.labels.counts(get_project(tx, key)["id"])


def rename_label(ctx, tx, q, body, key):
    """Rename `from` to `to` on every ticket in the project (TKT-21). If `to` already exists this merges
    the two; an empty `to` removes the label everywhere. `from` matches exactly (so case fixes work)."""
    p = get_project(tx, key)
    old = str(body.get("from") or "").strip()
    new = str(body.get("to") or "").strip()
    actor = str(body.get("actor", ""))
    if not old:
        raise ApiError(400, "'from' is required")
    return apply_label_rename(ctx, tx, p, old, new, actor)


def apply_label_rename(ctx, tx, p, old, new, actor):
    """The shared rename/merge/removal: every ticket's labels, one label.renamed (subject KEY/<old label>, no
    per-ticket events), a version bump per ticket (A.5). No ticket with the label: 404."""
    ts, changed, ids = now(), [], []
    for r in tx.labels.tickets_with(p["id"], old):
        out, seen = [], set()
        for l in decode_labels(r["labels"]):
            l = new if l == old else l
            if l and l.lower() not in seen:
                seen.add(l.lower())
                out.append(l)
        tx.tickets.update(r["id"], {"labels": encode_labels(out), "updated_at": ts})
        tx.history.add(r["id"], "labels", r["labels"], encode_labels(out), actor, ts, ctx.principal)
        changed.append(f"{p['key']}-{r['number']}")
        ids.append(r["id"])
    if not changed:
        raise ApiError(404, f"no ticket in {p['key']} has the label '{old}'")
    tx.projects.touch(p["id"], ts)
    tx.versions.bump_many("tickets", ids)
    result = {"from": old, "to": new or None, "tickets": changed}
    emit(ctx, tx, "label.renamed", "label", f"{p['key']}/{old}", dict(result), ts, p["key"], actor)
    return result


def release(ctx, tx, q, body, key):
    """Move Done tickets to Released under one release name (TKT-18). Default: all of Done.
    "Done" and "Released" are the workflow's ready and released statuses; a workflow may have no release step."""
    p = get_project(tx, key)
    name, rows, _ = apply_release(ctx, tx, p, body.get("keys"), body.get("name"), body.get("comment"),
                                  str(body.get("actor", "")))
    return {"release": name, "tickets": [f"{p['key']}-{r['number']}" for r in rows]}


def apply_release(ctx, tx, p, keys, name, comment, actor):
    """The shared release (TKT-18; ADR-0009 E5): the ready tickets (all, or `keys`) move to the released status
    under `name`, added to that release when it exists. Events: release.created, then per ticket ticket.moved with
    data.release (and comment.created with a comment); each ticket's version goes up. Returns (name, rows,
    existed). Legacy answers 400 where v1 answers 409 no_release_step / nothing_to_release."""
    statuses = project_statuses(tx, p["id"])
    ready, shipped = status_of_kind(statuses, "ready"), status_of_kind(statuses, "released")
    if not (ready and shipped):
        raise ApiError(400, f"the workflow of project {p['key']} has no release step", code="no_release_step",
                       v1_status=409)
    done = {f"{p['key']}-{r['number']}": r for r in tx.tickets.in_status(p["id"], ready["id"])}
    keys = parse_keys(keys) if keys is not None else list(done)
    rows = []
    for k in keys:
        k = k.upper()
        if k not in done:
            message = f"{k} is not in {ready['label']} in project {p['key']}"
            raise ApiError(400, message, code="validation_failed", field="tickets",
                           details=[{"field": "tickets", "code": "invalid_value", "message": message}])
        rows.append(done[k])
    if not rows:
        raise ApiError(400, f"nothing in {ready['label']} to release in {p['key']}", code="nothing_to_release",
                       v1_status=409)
    ts = now()
    name = name or default_release_name(tx, p)
    existed = tx.releases.exists(p["id"], str(name).strip())
    name = ensure_release(tx, p, name, actor, ts, principal=ctx.principal)
    pos = end_position(tx, p["id"], shipped["id"])
    keys = [f"{p['key']}-{r['number']}" for r in rows]
    emit(ctx, tx, "release.created", "release", f"{p['key']}/{name}", {"name": name, "tickets": keys}, ts, p["key"],
         actor)
    for i, r in enumerate(rows):
        tx.tickets.update(r["id"], {"status": shipped["id"], "release_name": name, "position": pos + i,
                                    "updated_at": ts})
        tx.history.add_many([(r["id"], "status", ready["id"], shipped["id"], actor, ts),
                             (r["id"], "release", r["release_name"] or None, name, actor, ts)], ctx.principal)
        emit(ctx, tx, "ticket.moved", "ticket", keys[i],
             {"ticket": ticket_summary(dict(r, status=shipped["id"]), p["key"]), "from": ready["id"],
              "to": shipped["id"], "release": name}, ts, p["key"], actor)
        if comment:
            add_ticket_comment(ctx, tx, p, dict(r, status=shipped["id"]), actor, str(comment), ts)
    tx.versions.bump_many("tickets", [r["id"] for r in rows])
    tx.projects.touch(p["id"], ts)
    return name, rows, existed


def create_ticket(ctx, tx, q, body, key):
    p = get_project(tx, key)
    title = str(body.get("title", "")).strip()
    if not title:
        raise ApiError(400, "title is required")
    statuses = project_statuses(tx, p["id"])
    status = normalize_status(body.get("status") or statuses[0]["id"], statuses)
    ttype = check_enum(body.get("type") or "task", TYPES, "type")
    prio = check_enum(body.get("priority") or "medium", PRIORITIES, "priority")
    parent_id = resolve_parent(tx, p, body.get("parent"))
    actor = str(body.get("actor") or body.get("created_by") or "")
    labels = labels_json(body.get("labels", []), tx, p["id"])
    row = insert_ticket(ctx, tx, p, title, str(body.get("description", "")), status, ttype, prio,
                        str(body.get("assignee", "")), labels, parent_id, body.get("blocked_by"), actor)
    return ticket_dict(row, p["key"], tx, full=True)


def insert_ticket(ctx, tx, p, title, description, status, ttype, prio, assignee, labels, parent_id, blocked_by,
                  actor):
    """The shared create: number, row, history, ticket.created, then the blockers (ticket.updated with
    changes.blocked_by, as the spec says). Returns the row as the legacy repository reads it."""
    num = p["next_number"]
    ts = now()
    tx.projects.take_number(p["id"], ts)
    tid = tx.tickets.create(p["id"], num, title, description, status, ttype, prio, assignee, labels, parent_id,
                            end_position(tx, p["id"], status), actor, ts, ctx.principal)
    tx.history.add(tid, "created", None, status, actor, ts, ctx.principal)
    row = tx.tickets.get_by_id(tid)
    key = f"{p['key']}-{num}"
    emit(ctx, tx, "ticket.created", "ticket", key, {"ticket": ticket_summary(row, p["key"])}, ts, p["key"], actor)
    if blocked_by:
        changed = set_blockers(tx, row, blocked_by, actor, ts, ctx.principal)
        if changed:
            emit(ctx, tx, "ticket.updated", "ticket", key,
                 {"ticket": ticket_summary(row, p["key"]),
                  "changes": {"blocked_by": {"old": sorted(changed[0], key=_ticket_key_order),
                                             "new": sorted(changed[1], key=_ticket_key_order)}}},
                 ts, p["key"], actor)
    return row


def show_ticket(ctx, tx, q, body, key):
    p, row = get_ticket(tx, key)
    d = ticket_dict(row, p["key"], tx, full=True)
    d["status_since"] = next((h["created_at"] for h in reversed(d["history"]) if h["field"] in ("status", "created")),
                             row["created_at"])
    return d


def update_ticket(ctx, tx, q, body, key):
    p, row = get_ticket(tx, key)
    row = apply_ticket_patch(ctx, tx, p, row, body, legacy=True)
    return ticket_dict(row, p["key"], tx, full=True)


# A ticket field as v1 names it in changes (§9): the stored column -> the field.
V1_FIELD = {"parent_id": "parent", "release_name": "release"}


def apply_ticket_patch(ctx, tx, p, row, body, legacy=False):
    """The shared ticket edit, legacy and v1 alike (v1 validated the body first). Writes the changes and their
    history, then the events in A.5's order: ticket.updated (non-status fields, blocked_by included),
    ticket.moved, comment.created. version goes up with any change but position (A.5). A no-op writes nothing; a
    position-only drag keeps updated_at in v1 (legacy rewrites it, as it always did). Returns the row after."""
    actor = str(body.get("actor", ""))
    changes = {}
    if "title" in body:
        t = str(body["title"]).strip()
        if not t:
            raise ApiError(400, "title cannot be empty")
        changes["title"] = t
    if "description" in body:
        changes["description"] = str(body["description"])
    if "assignee" in body:
        changes["assignee"] = str(body["assignee"] or "")
    if "type" in body:
        changes["type"] = check_enum(body["type"], TYPES, "type")
    if "priority" in body:
        changes["priority"] = check_enum(body["priority"], PRIORITIES, "priority")
    if "labels" in body:
        changes["labels"] = labels_json(body["labels"], tx, p["id"], row["id"])
    if "parent" in body:
        changes["parent_id"] = resolve_parent(tx, p, body["parent"])
    if "status" in body:
        st = normalize_status(body["status"], project_statuses(tx, p["id"]))
        if st != row["status"]:
            changes["status"] = st
            if "position" not in body:
                changes["position"] = end_position(tx, p["id"], st)
    if "position" in body:
        changes["position"] = float(body["position"])
    ts = now()
    if "release" in body:
        changes["release_name"] = ensure_release(tx, p, body["release"], actor, ts, body.get("release_at"),
                                                 ctx.principal)
    changes = {k: v for k, v in changes.items() if row[k] != v}
    blockers = set_blockers(tx, row, body["blocked_by"], actor, ts, ctx.principal) if "blocked_by" in body else None
    if blockers and not changes:
        tx.tickets.touch(row["id"], ts)
    if changes:
        position_only = set(changes) == {"position"}
        changes["updated_at"] = ts
        if position_only and not legacy:  # a drag is presentation: updated_at stays (A.5)
            del changes["updated_at"]
        tx.tickets.update(row["id"], changes)
        entries = []
        for f, v in changes.items():
            if f in ("updated_at", "position", "description"):
                if f == "description":
                    entries.append((row["id"], f, None, "(edited)", actor, ts))
                continue
            old, new = str(row[f]), str(v)
            if f == "parent_id":  # ticket keys since revision 0002, never row ids (TKT-119)
                keys = tx.tickets.keys({i for i in (row[f], v) if i is not None})
                old, new = keys.get(row[f], old), keys.get(v, new)
            entries.append((row["id"], "release" if f == "release_name" else f, old, new, actor, ts))
        tx.history.add_many(entries, ctx.principal)
        if legacy or not position_only:
            tx.projects.touch(p["id"], ts)
    after = tx.tickets.get_by_id(row["id"])
    event_changes = ticket_changes(tx, row, after, changes, blockers)
    key = f"{p['key']}-{row['number']}"
    if event_changes or "status" in changes:
        tx.versions.bump("tickets", row["id"])
    if event_changes:
        emit(ctx, tx, "ticket.updated", "ticket", key, {"ticket": ticket_summary(after, p["key"]),
                                                       "changes": event_changes}, ts, p["key"], actor)
    if "status" in changes:
        emit(ctx, tx, "ticket.moved", "ticket", key, {"ticket": ticket_summary(after, p["key"]),
                                                     "from": row["status"], "to": after["status"]},
             ts, p["key"], actor)
    if body.get("comment"):
        add_ticket_comment(ctx, tx, p, after, actor, str(body["comment"]), ts)
    return after


def ticket_changes(tx, before, after, changed, blockers):
    """changes of a ticket.updated event (§9), v1 names and values: description as {changed: true}, labels and
    blocked_by as key lists, parent as a key, assignee and release null when empty. Status and position are not
    among them (ticket.moved; presentation)."""
    out = {}
    for f in changed:
        if f in ("status", "position", "updated_at"):
            continue
        name = V1_FIELD.get(f, f)
        if f == "description":
            out[name] = {"changed": True}
        elif f == "labels":
            out[name] = {"old": decode_labels(before["labels"]), "new": decode_labels(after["labels"])}
        elif f == "parent_id":
            keys = tx.tickets.keys({i for i in (before[f], after[f]) if i is not None})
            out[name] = {"old": keys.get(before[f]), "new": keys.get(after[f])}
        else:
            out[name] = {"old": before[f] or None, "new": after[f] or None}
    if blockers:
        out["blocked_by"] = {"old": sorted(blockers[0], key=_ticket_key_order),
                             "new": sorted(blockers[1], key=_ticket_key_order)}
    return out


def delete_ticket(ctx, tx, q, body, key):
    p, row = get_ticket(tx, key)
    remove_ticket(ctx, tx, p, row, q.get("actor", [""])[0])
    return {"deleted": f"{p['key']}-{row['number']}"}


def remove_ticket(ctx, tx, p, row, actor):
    """The shared delete: ticket.deleted with the last summary; its comments and history go with it."""
    key = f"{p['key']}-{row['number']}"
    emit(ctx, tx, "ticket.deleted", "ticket", key, {"ticket": ticket_summary(row, p["key"])}, now(), p["key"], actor)
    tx.tickets.delete(row["id"])


def add_comment(ctx, tx, q, body, key):
    p, row = get_ticket(tx, key)
    text = str(body.get("body", "")).strip()
    if not text:
        raise ApiError(400, "body is required")
    add_ticket_comment(ctx, tx, p, row, str(body.get("author", "")), text, now())
    return ticket_dict(row, p["key"], tx, full=True)


# The release version (TKT-67). Its one source is the VERSION file, also read by bin/lesto, mcp_server.py
# and packaging. Bump it there; /api/meta and /api/health report it as "version".
__version__ = (ROOT / "VERSION").read_text().strip()


def app_version():
    """A stamp of the web app's files, reported as "build" (not the release version). The page polls it and
    reloads itself when it changes, so an open tab or a home-screen web app picks up new UI without a manual
    reload (static files are served live)."""
    h = hashlib.sha1()
    roots = [STATIC]
    if FACES_DIR and FACES_DIR.is_dir() and STATIC.resolve() not in FACES_DIR.parents:  # portraits kept elsewhere
        roots.append(FACES_DIR)
    for root in roots:
        for f in sorted(root.rglob("*")):
            if f.is_file():
                st = f.stat()
                h.update(f"{root.name}/{f.relative_to(root)}:{st.st_mtime_ns}:{st.st_size};".encode())
    return h.hexdigest()[:12]


def face_photos():
    """Names with a portrait in FACES_DIR, lower case: both <name>.jpg and <name>-bust.jpg (the large view) must
    exist. A face for that name shows the photo; everyone else, and every face when there are none, keeps the
    generated face."""
    d = FACES_DIR
    if not d or not d.is_dir():
        return []
    return sorted(f.stem for f in d.glob("*.jpg")
                  if not f.stem.endswith("-bust") and f.stem == f.stem.lower() and (d / f"{f.stem}-bust.jpg").is_file())


def mcp_setup(with_path, root=None, in_checkout=None):
    """How an MCP client on this machine starts this install's MCP server (TKT-285), for the board's setup guide:
    a checkout has no `lesto` command, so it is `python3 <checkout>/mcp_server.py`; a package (pipx, pip, the
    release zip's /usr/local/bin/lesto) has `lesto mcp`. The checkout's path names the machine's user, so
    `with_path` is true only for a request that may read the board (GET /meta itself needs no token)."""
    root = ROOT if root is None else Path(root)
    if IN_CHECKOUT if in_checkout is None else in_checkout:
        return {"install": "checkout", **({"command": ["python3", str(root / "mcp_server.py")]} if with_path else {})}
    return {"install": "package", "command": ["lesto", "mcp"]}


def meta(ctx, tx, q, body):
    """Open to anyone; `photos` and `status_labels` (every workflow's labels, for the activity feed, which spans
    projects) are empty for a caller who may not see the team (TKT-327, api_v1.sees_team)."""
    labels = api_v1.team_labels(ctx, tx)
    photos = face_photos() if api_v1.sees_team(ctx) else []
    return {"version": __version__, "build": app_version(), "photos": photos, "statuses": DEFAULT_STATUSES, "status_labels": labels,
            "types": TYPES, "priorities": PRIORITIES, "stuck_days": STUCK_DAYS}


def activity(ctx, tx, q, body):
    """Recent changes and comments, newest first (TKT-24). Filters: project, actor, since (ISO time), limit."""
    limit = min(int(q.get("limit", ["50"])[0]), 500)
    filters = {f: q[f][0] for f in ("project", "since", "actor") if f in q}
    # legacy_since: an unparseable `since` is compared as text, as this frozen endpoint always did (TKT-145);
    # nothing else passes it, and v1 refuses such a value (TKT-105)
    hist = tx.history.recent(limit=limit, legacy_since=True, **filters)
    comm = tx.comments.recent(limit=limit, legacy_since=True, **filters)
    def val(field, v):
        # parent changes hold ticket keys since revision 0002 (TKT-119), which rewrote the older row ids to the
        # key of the ticket holding that id; an id left over is a ticket that was already gone, shown as null
        if field != "parent_id":
            return v
        return v if v and "-" in v else None

    entries = [((r["created_at"], 0, r["id"]), {
        "ticket": f"{r['pkey']}-{r['number']}", "title": r["title"], "type": r["type"],
        "field": "parent" if r["field"] == "parent_id" else r["field"],
        "old": val(r["field"], r["old_value"]), "new": val(r["field"], r["new_value"]),
        "actor": legacy_name(r["actor_principal"], r["actor"]), "at": r["created_at"]}) for r in hist]
    entries += [((r["created_at"], 1, r["id"]), {
        "ticket": f"{r['pkey']}-{r['number']}", "title": r["title"], "type": r["type"], "field": "comment",
        "old": None, "new": r["body"], "actor": legacy_name(r["author_principal"], r["author"]),
        "at": r["created_at"]}) for r in comm]
    entries.sort(key=lambda e: e[0], reverse=True)
    return [e for _, e in entries[:limit]]


def backups(ctx, tx, q, body):
    return [{"file": b.name, "bytes": b.stat().st_size} for b in (list_exports() if EXTERNAL_DB else list_backups())]


def backup_now(ctx, tx, q, body):
    """Runs under the write lock with no transaction open (TX_MODES: "lock"), so the snapshot has every write. The
    mirror copy runs after the lock is released, before the response (run_locked)."""
    try:
        name = make_backup("manual", deferred()).name
    except Exception as e:  # noqa: BLE001
        _set_status(backup_error={"at": time.time(), "message": f"{type(e).__name__}: {e}"})
        raise
    _dirty.clear()  # safe: we hold the write lock, so this snapshot has every write
    _set_status(dirty_since=None)
    return {"backup": name}


def export_all(ctx, tx, q, body):
    out = []
    for p in tx.projects.list_by_key():
        d = project_dict(p)
        d["tickets"] = [ticket_dict(t, p["key"], tx, full=True, stored=True)
                        for t in tx.tickets.list_by_number(p["id"])]
        out.append(d)
    return {"exported_at": now(), "projects": out,
            "workflows": [workflow_dict(tx, w) for w in tx.workflows.list_by_id()]}


def database_health():
    """type, reachable, latency_ms and the schema; never a host, user, database name or password (ADR-0010 §1,
    TKT-55). The round trip is made only while serving: a refused database (newer, unknown, ...) is not opened."""
    out = {**SCHEMA_STATE.health(), "type": DB_CONFIG.type}
    if EXTERNAL_DB:  # plus reachable/since while connecting, lease, pool_size, pool_checked_out, warnings
        out.update(external_health())
    if SCHEMA_STATE.serving:
        out.update(STORE.ping())
    return out


def health(ctx, tx, q, body):
    """No transaction: it must answer in every schema state (TX_MODES: None, so tx is None). On a server database
    `ok` also needs the database to answer now."""
    database = database_health()
    ok = SCHEMA_STATE.serving and (not EXTERNAL_DB or database.get("reachable") is True)
    findings = health_findings()
    return {"ok": ok, "backups": backup_health(), "version": __version__, "build": app_version(),
            "exposed": EXPOSED, "database": database, "warnings": [text for _, text in findings],
            "warning_codes": list(dict.fromkeys(code for code, _ in findings))}


ROUTES = [
    ("GET", r"/api/meta", meta),
    ("GET", r"/api/health", health),
    ("GET", r"/api/backups", backups),
    ("POST", r"/api/backups", backup_now),
    ("GET", r"/api/export", export_all),
    ("GET", r"/api/activity", activity),
    ("GET", r"/api/workflows", list_workflows),
    ("POST", r"/api/workflows", create_workflow),
    ("PATCH", r"/api/workflows/(\d+)", update_workflow),
    ("DELETE", r"/api/workflows/(\d+)", delete_workflow),
    ("GET", r"/api/projects", list_projects),
    ("POST", r"/api/projects", create_project),
    ("GET", r"/api/projects/([^/]+)", show_project),
    ("PATCH", r"/api/projects/([^/]+)", update_project),
    ("DELETE", r"/api/projects/([^/]+)", delete_project),
    ("GET", r"/api/projects/([^/]+)/board", board),
    ("POST", r"/api/projects/([^/]+)/workflow", switch_project_workflow),
    ("POST", r"/api/projects/([^/]+)/release", release),
    ("GET", r"/api/projects/([^/]+)/labels", list_labels),
    ("POST", r"/api/projects/([^/]+)/labels/rename", rename_label),
    ("GET", r"/api/projects/([^/]+)/tickets", list_tickets),
    ("POST", r"/api/projects/([^/]+)/tickets", create_ticket),
    ("GET", r"/api/tickets/([^/]+)", show_ticket),
    ("PATCH", r"/api/tickets/([^/]+)", update_ticket),
    ("DELETE", r"/api/tickets/([^/]+)", delete_ticket),
    ("POST", r"/api/tickets/([^/]+)/comments", add_comment),
]
ROUTES = [(m, re.compile(p + r"/?$"), f) for m, p, f in ROUTES]

# What a handler gets as `tx`. Default: store.read() for GET, store.write(ctx) for any other method.
# "lock": the write lock but no transaction (a snapshot must not interleave with a write); None: no database.
TX_MODES = {health: None, backup_now: "lock"}


def tx_mode(fn, method):
    return TX_MODES[fn] if fn in TX_MODES else ("read" if method == "GET" else "write")


# The scope each legacy route needs (TKT-84), by the rules of its v1 successor (ADR-0009 §4, O3): reads `read`,
# ticket/comment/label/release and project create/update writes `write`; export, backups, deleting a project and
# anything that changes workflows `admin`; meta and health none (health's details need `read`). Setting a project's
# `path` needs admin too (the field rule, in create_project/update_project).
LEGACY_SCOPES = {meta: "none", health: "none", backups: "admin", backup_now: "admin", export_all: "admin",
                 create_workflow: "admin", update_workflow: "admin", delete_workflow: "admin",
                 delete_project: "admin", switch_project_workflow: "admin",
                 create_project: "write", update_project: "write", release: "write", rename_label: "write",
                 create_ticket: "write", update_ticket: "write", delete_ticket: "write", add_comment: "write"}


def legacy_scope(fn, method):
    """A route missing from LEGACY_SCOPES needs read for a GET and admin for anything else (fail closed)."""
    return LEGACY_SCOPES.get(fn, "read" if method == "GET" else "admin")


def public_health(full, scope):
    """What health shows a caller: ok, version and build to anyone; the rest (exposed, backups, database, warnings) needs read
    (ADR-0009 §11). In token-free mode everyone is the local admin and sees it all, as before."""
    if scope_allows(scope, "read"):
        return full
    return {"ok": full["ok"], "version": full["version"], "build": full["build"]}


# The legacy /api is frozen and deprecated (ADR-0009 §1, O1, E1): every response keeps its body and status and adds
# Deprecation (RFC 9745, the date v1 shipped), Sunset (RFC 8594, once the removal release is dated: set it here at
# launch) and Link to the v1 successor. Removal: the first minor release after the public launch.
LEGACY_DEPRECATED_AT = 1794441600  # 2026-11-12T00:00:00Z, the release that ships /api/v1 (TKT-104)
LEGACY_SUNSET = None  # e.g. "Mon, 01 Mar 2027 00:00:00 GMT"; None until the removal release has a date
LEGACY_SUCCESSORS = ((re.compile(r"^/api/activity/?$"), "/api/v1/events"),
                     (re.compile(r"^/api/projects/([^/]+)/release/?$"), r"/api/v1/projects/\1/releases"))


def legacy_successor(path):
    """The v1 path that replaces a legacy one, or None (an unknown path)."""
    for rx, repl in LEGACY_SUCCESSORS:
        if rx.match(path):
            return rx.sub(repl, path)
    candidate = "/api/v1" + path[len("/api"):].rstrip("/")
    return candidate if any(r.regex.match(candidate) for r in api_v1.ROUTES) else None


def legacy_headers(path):
    headers = {"Deprecation": f"@{LEGACY_DEPRECATED_AT}"}
    if LEGACY_SUNSET:
        headers["Sunset"] = LEGACY_SUNSET
    successor = legacy_successor(path)
    if successor:
        headers["Link"] = f'<{successor}>; rel="successor-version"'
    return headers


def is_v1(path):
    return path in ("/api", "/api/v1") or path.startswith("/api/v1/")


class _ThisModule:
    """This module's namespace as an object, live (the same dict), for v1's handlers: works for __main__, for
    lesto.server and for a test's fresh import alike, without importing server.py a second time."""


_core = _ThisModule()
_core.__dict__ = globals()
api_v1.install(_core)


def request_agent(method, q, body):
    """The acting agent a client names: `actor` in a write body, or ?actor= on DELETE (ADR-0009 §4)."""
    value = q.get("actor", [None])[0] if method == "DELETE" else body.get("actor")
    return str(value) if value not in (None, "") else None


def security_headers():
    """TKT-56: headers for every response. The CSP allows only this origin: the page's CSS and JS are files
    (static/app.css, static/app.js, TKT-129), so no inline <script> or <style> runs and there are no hashes to keep
    in sync. style-src-attr keeps 'unsafe-inline' for the many style="" attributes; style-src is the fallback for
    browsers that don't know style-src-elem/-attr, so it allows both."""
    csp = ("default-src 'none'; "
           "script-src 'self'; "
           "style-src 'self' 'unsafe-inline'; "
           "style-src-elem 'self'; "
           "style-src-attr 'unsafe-inline'; "
           "img-src 'self' data:; font-src 'self'; connect-src 'self'; manifest-src 'self'; "
           "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
    out = {"Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff",
           "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin"}
    if secure_cookies():  # an https LESTO_PUBLIC_URL (TKT-244): this host only, so no includeSubDomains
        out["Strict-Transport-Security"] = "max-age=31536000"
    return out


class SlowClient(BaseException):
    """The client stopped sending its request body (TKT-244). A BaseException, so that neither pipeline's
    `except Exception` turns it into a 500: it is raised only while reading the body, before any transaction, and
    caught by Handler._serve, which closes the connection."""


class _TimedBody:
    """The request stream, with a read timeout reported as SlowClient."""

    def __init__(self, raw):
        self._raw = raw

    def read(self, *args):
        try:
            return self._raw.read(*args)
        except TimeoutError:
            raise SlowClient() from None

    def __getattr__(self, name):
        return getattr(self._raw, name)


class BoundedServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on connections served at once (TKT-244): one thread per connection, so
    without a cap a flood of slow clients is a flood of threads. Past the cap a connection gets a bare 503 from
    the accept loop and is closed; the request timeout (Handler.timeout) frees the slots of silent clients."""
    BUSY = (b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\nContent-Type: application/json\r\n"
            b"Content-Length: 46\r\nConnection: close\r\n\r\n"
            b'{"error": "unavailable: too many connections"}')
    # The listen backlog (TKT-266). socketserver's default is 5 on Python 3.10 to 3.13 at least: connections that arrive faster
    # than the accept loop takes them (it starts one thread each) overflowed it, and macOS then resets them while
    # Linux leaves them waiting for a retransmit. The kernel lowers this to its own limit (kern.ipc.somaxconn,
    # net.core.somaxconn) where that is smaller.
    request_queue_size = 128

    def __init__(self, *args, **kwargs):
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._held = set()   # the connections that hold a slot, so each gives it back exactly once
        self._held_lock = threading.Lock()
        self.refused = 0
        # The stop request (TKT-348, TKT-349): a flag, and a pipe that wakes the accept loop. See stop_on_signals.
        self.stop_signal = None
        self._stop_requested = False
        self._stopped = threading.Event()
        self._wakes_on_signals = False   # stop_on_signals made the pipe Python's wakeup fd: then it is never closed
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        # Last: on a busy port it calls server_close(), which closes the pipe, and raises the OSError main() reads.
        super().__init__(*args, **kwargs)

    def request_stop(self, signum=None):
        """Ask the accept loop to return: it reads the flag before every accept and at least every
        poll_interval. Only two attributes are set; no lock, no log line, no system call, nothing raised. The
        signal handler (stop_on_signals) does the same without calling this, and there the loop wakes at once,
        from the byte Python's C-level handler writes to the pipe."""
        if signum is not None and self.stop_signal is None:
            self.stop_signal = signum
        self._stop_requested = True

    def serve_forever(self, poll_interval=0.5):
        """socketserver's loop, with the stop request read from the flag before every accept. It returns
        normally; the caller's `finally` does the shutdown steps. The request is never cleared: a server that
        was asked to stop does not serve again (socketserver's can be restarted; nothing here does that)."""
        self._stopped.clear()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self, selectors.EVENT_READ)
                selector.register(self._wake_r, selectors.EVENT_READ)
                while not self._stop_requested:
                    for key, _ in selector.select(poll_interval):
                        if self._stop_requested:
                            break
                        if key.fileobj is self:
                            self._handle_request_noblock()
                        else:   # a signal's byte without a stop request: read it, or the select never waits again
                            try:
                                os.read(self._wake_r, 4096)
                            except OSError:
                                pass
                    self.service_actions()
        finally:
            self._stopped.set()

    def shutdown(self):
        """From another thread, as socketserver's: stop the loop and wait until it has returned (and, like
        socketserver's, for ever if it never ran). Only the flag, which the loop reads every poll_interval."""
        self._stop_requested = True
        self._stopped.wait()

    def backoff(self, seconds):
        """Sleep, but no longer than until a stop signal: the handler raises nothing that would end a sleep."""
        deadline = time.monotonic() + seconds
        while self.stop_signal is None and (left := deadline - time.monotonic()) > 0:
            time.sleep(min(left, 0.2))

    def server_close(self):
        """Also closes the pipe, unless it is Python's wakeup fd (stop_on_signals; the server process, never a
        test's in-process server). Then it stays open until the process ends: the C-level signal handler may
        write to that number in any thread at any moment, and after a close the number can belong to a snapshot
        or to the database, where a stray byte is corruption and the write succeeds (TKT-348's R1). Nothing in
        Python writes to the pipe."""
        super().server_close()
        if self._wakes_on_signals:
            return
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:   # closed already: server_close may be called twice
                pass

    def _release_slot(self, request):
        with self._held_lock:
            held = request in self._held
            self._held.discard(request)
        if held:
            self._slots.release()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.refused += 1
            if self.refused == 1 or self.refused % 1000 == 0:
                log(f"too many connections: {MAX_CONNECTIONS} are being served (LESTO_MAX_CONNECTIONS); refused "
                    f"{self.refused} so far with 503")
            try:
                request.settimeout(1)
                request.sendall(self.BUSY)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        with self._held_lock:
            self._held.add(request)
        try:
            super().process_request(request, client_address)
        except Exception:
            # No thread was started, as far as we can tell. Thread.start() can also fail when the thread runs or
            # is done (TKT-267, TKT-348): then the slot is already back, or comes back in the thread's `finally`
            # as well, and giving it back twice raised ValueError in place of the first exception.
            self._release_slot(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release_slot(request)


class Handler(BaseHTTPRequestHandler):
    server_version = f"{NAME}/1.0"
    timeout = REQUEST_TIMEOUT   # the socket's timeout: reading the request and writing the answer (TKT-244)

    def setup(self):
        super().setup()
        self.rfile = _TimedBody(self.rfile)

    def _serve(self, fn, *args):
        """Run one request; a client that stops sending its body, or stops reading the answer, loses the
        connection instead of holding the thread."""
        forget_names()  # who is shown (TKT-320): the names are read again for each request
        try:
            return fn(*args)
        except (SlowClient, TimeoutError):
            self.close_connection = True
        finally:
            forget_names()

    def end_headers(self):
        # Here rather than in _send so every response carries them, send_error()'s included (TKT-56).
        for name, value in security_headers().items():
            self.send_header(name, value)
        super().end_headers()

    def send_response(self, code, message=None):
        super().send_response(code, message)
        path = urlparse(getattr(self, "path", "") or "").path  # unset when the request line itself was bad
        if path.startswith("/api/") and not is_v1(path):  # every legacy response: errors and send_error's too
            for name, value in legacy_headers(path).items():
                self.send_header(name, value)
            if code != 429:  # the quota left (TKT-111); a 429 carries its own bucket's numbers
                for name, value in getattr(self, "_quota", {}).items():
                    self.send_header(name, value)

    def log_message(self, fmt, *args):
        if env("LOG"):
            super().log_message(fmt, *args)

    def _send(self, status, payload, ctype="application/json", headers=None, cache="no-store"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, indent=1).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def _refused(self, method):
        """Send 403/415 and return True if the request fails the TKT-51 checks (DNS rebinding, CSRF)."""
        if not host_allowed(self.headers.get("Host")):
            self._send(403, {"error": "host not allowed; add it to LESTO_ALLOWED_HOSTS"})
            return True
        if method == "GET":
            return False
        # A cross-site page can only send form-like "simple" requests (text/plain, urlencoded) without a CORS
        # preflight, which we never grant, so requiring JSON blocks CSRF. Origin is a second check.
        origin = self.headers.get("Origin")
        if origin is not None and not host_allowed(urlparse(origin).netloc):
            self._send(403, {"error": "origin not allowed"})
            return True
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send(415, {"error": "writes need Content-Type: application/json"})
            return True
        return False

    def _body_length(self, method):
        """The request body's length, checked before any of it is read (TKT-54). Sends 411/400/413 and returns
        None if it can't be accepted. POST and PATCH must say how long they are (every client sends
        Content-Length: 0 for an empty body); a DELETE without one has no body."""
        raw = self.headers.get("Content-Length")
        if self.headers.get("Transfer-Encoding") or (raw is None and method in ("POST", "PATCH")):
            self.close_connection = True
            self._send(411, {"error": "Content-Length is required"})
            return None
        if raw is not None and not raw.strip().isdigit():
            self.close_connection = True
            self._send(400, {"error": "invalid Content-Length"})
            return None
        length = int(raw or 0)
        if length > MAX_BODY_BYTES:
            self.close_connection = True  # the unread body must not be parsed as the next request
            self._send(413, {"error": f"request body too large (at most {MAX_BODY_BYTES // 1024} KB)"})
            return None
        return length

    def _legacy_auth(self, fn, request_id):
        """TKT-84 on the legacy /api: the request's context (api_v1.authenticate, so the same rules), or None after
        sending the refusal in the legacy shape, {"error": "<text>"}: 401 + WWW-Authenticate for a missing or bad
        token, 403 for a scope too small, 503 when the token can't be checked now."""
        try:
            limited = fn is not health  # TKT-111: the address before the token is looked up, the principal after
            if limited:
                api_v1.limit_address(self.headers, self.client_address[0], self._quota)
            auth = api_v1.authenticate(self.headers, request_id, self.command, self.client_address[0],
                                       self.request_version)
            if limited:
                api_v1.limit_principal(auth, self.command, self._quota)
            need = legacy_scope(fn, self.command)
            if not scope_allows(auth.scope, need):
                if auth.scope is None:
                    raise api_v1.no_credentials(auth)
                raise ApiError(403, f"this needs the {need} scope")
            if need != "none":
                api_v1.require_password_changed(auth, None)  # a one-time password opens nothing on the legacy API
            return auth
        except ApiError as e:
            self.close_connection = True  # any request body stays unread
            self._send(e.status, {"error": e.message}, headers=e.headers)
        except (StoreBusy, StoreUnavailable) as e:
            log(f"database unavailable checking a token (request {request_id}): {type(e).__name__}")
            self.close_connection = True
            self._send(503, {"error": "unavailable: the token can't be checked now; try again"},
                       headers={"Retry-After": "5"})
        except Exception:  # noqa: BLE001 -- details go to server.log under an id, never to the client (TKT-55)
            log(f"internal error {request_id} checking a token:\n{traceback.format_exc().rstrip()}")
            self.close_connection = True
            self._send(500, {"error": "internal error", "id": request_id})
        return None

    def _api(self, method):
        self._quota = {}  # the RateLimit-* headers of this request, once a bucket counted it (TKT-111)
        if self._refused(method):
            return
        url = urlparse(self.path)
        for m, rx, fn in ROUTES:
            match = rx.match(url.path)
            if m == method and match:
                break
        else:
            return self._send(404, {"error": "not found"})
        request_id = new_request_id()
        auth = self._legacy_auth(fn, request_id)  # TKT-84: the same tokens as v1; bodies unchanged otherwise
        if auth is None:
            return
        if fn is health:
            return self._send(200, public_health(health(None, None, {}, {}), auth.scope))
        if EXTERNAL_DB and not DB_STATUS["connected"]:  # startup is still reaching the database (ADR-0010 §6)
            self.close_connection = True
            return self._send(503, {"error": "unavailable: the database is unreachable; try again"},
                              headers={"Retry-After": "5"})
        if not SCHEMA_STATE.serving:  # newer, pending, blocked or unknown: stay up, but touch nothing (ADR-0010 §4)
            self.close_connection = True  # any request body stays unread
            if EXTERNAL_DB and DB_STATUS["starting"]:  # checking or migrating the schema (TKT-122)
                return self._send(503, {"error": "unavailable: Lesto is starting (checking or migrating the "
                                                 "database schema); try again"}, headers={"Retry-After": "5"})
            return self._send(503, {"error": f"unavailable: the database schema is {SCHEMA_STATE.state}",
                                    "schema": SCHEMA_STATE.state}, headers={"Retry-After": "60"})
        if EXTERNAL_DB and LEASE is not None and LEASE.state == "lost" and tx_mode(fn, method) == "write":
            _lease_kick.set()  # reads go on; writes wait for the lease (ADR-0010 §3 "Lease loss")
            self.close_connection = True
            return self._send(503, {"error": "unavailable: this server lost its database lease; writes are paused "
                                             "until it is back", "lease": "lost"}, headers={"Retry-After": "5"})
        length = self._body_length(method)
        if length is None:
            return
        try:
            body = {}
            if length:
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ApiError(400, "JSON body must be an object")
            if method != "GET":
                check_field_lengths(body)
            q = parse_qs(url.query)
            ctx = dataclasses.replace(auth, agent=request_agent(method, q, body))
            mode = tx_mode(fn, method)
            if mode == "write":
                # The write lock, BEGIN IMMEDIATE, the handler, COMMIT (fsync'd), then mark_dirty, still under the
                # lock; the response goes out only after all of that.
                with STORE.write(ctx, on_commit=mark_dirty) as tx:
                    result = fn(ctx, tx, q, body, *match.groups())
                    tx.meta.bump_revision()  # every write transaction (the ETag source of TKT-114)
                    flush_token_uses(tx)  # token last-used times ride along, at most hourly
            elif mode == "lock":   # the snapshot under the lock; its mirror copy after it (TKT-64)
                result = run_locked(lambda: fn(ctx, None, q, body, *match.groups()))
            elif mode == "read":
                with STORE.read(ctx) as tx:
                    result = fn(ctx, tx, q, body, *match.groups())
            else:
                result = fn(ctx, None, q, body, *match.groups())
            self._send(201 if method == "POST" else 200, result)
        except ApiError as e:
            self._send(e.status, {"error": e.message})
        except json.JSONDecodeError:
            self._send(400, {"error": "invalid JSON"})
        except StoreBusy:  # another process held the database's write lock past busy_timeout (ADR-0010 §3)
            log(f"database busy on {method} {url.path} (request {request_id})")
            self._send(503, {"error": "unavailable: the database is busy; try again"}, headers={"Retry-After": "5"})
        except StoreUnavailable as e:  # a server database: unreachable, connection lost, or no pooled connection
            log(f"database unavailable on {method} {url.path} (request {request_id}): {e}")
            self._send(503, {"error": "unavailable: the database is unreachable or busy; try again"},
                       headers={"Retry-After": "5"})
        except Exception:  # noqa: BLE001 -- details go to server.log under an id, never to the client (TKT-55)
            log(f"internal error {request_id} on {method} {url.path}:\n{traceback.format_exc().rstrip()}")
            self._send(500, {"error": "internal error", "id": request_id})

    def _v1(self, method, head=False):
        """/api and /api/v1/...: the v1 pipeline (lesto/api/v1.py, ADR-0009 A.1), then the transport. `head`
        (TKT-319): the request was a HEAD. The pipeline ran once, as the GET it stands for, and the answer is that
        GET's status and headers, Content-Length included (RFC 9110 §9.3.2), without the body. The request line's
        version goes along for a HEAD as for every method: token-free mode refuses what looks proxied (TKT-328)."""
        out = api_v1.handle(method, self.path, self.headers, self.rfile, self.client_address[0],
                            self.request_version)
        if out.close:
            self.close_connection = True
        self.send_response(out.status)
        for name, value in out.headers.items():
            for one in (value if isinstance(value, (list, tuple)) else (value,)):  # a login sets two cookies
                self.send_header(name, one)
        self.send_header("API-Version", api_v1.API_VERSION)
        if out.status != 204:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out.body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if out.body and not head:
            self.wfile.write(out.body)

    def do_GET(self):
        self._serve(self._get)

    def _get(self):
        path = urlparse(self.path).path
        if is_v1(path):
            return self._v1("GET")
        if path.startswith("/api/"):
            return self._api("GET")
        if self._refused("GET"):
            return
        if path == "/favicon.ico":
            f = STATIC / "favicon.svg"
        elif path == "/apple-touch-icon.png":
            f = STATIC / "apple-touch-icon.png"
        elif path == "/manifest.webmanifest":
            f = STATIC / "manifest.webmanifest"
        elif path in ("/", "/index.html") or not path.startswith("/static/"):
            f = STATIC / "index.html"
        elif path.startswith("/static/faces/"):
            return self._face(path[len("/static/faces/"):])
        else:
            f = (STATIC / path[len("/static/"):]).resolve()
            if STATIC.resolve() not in f.parents or not f.is_file():
                return self._send(404, {"error": "not found"})
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".ico": "image/x-icon",
                 ".webmanifest": "application/manifest+json", ".woff2": "font/woff2",
                 ".txt": "text/plain; charset=utf-8"}.get(f.suffix, "application/octet-stream")
        self._send(200, f.read_bytes(), ctype)

    def _face(self, name):
        """A portrait: from FACES_DIR, and only as .jpg (TKT-59). It shows a person of the team, so it is for a
        caller who may see the team (TKT-327, api_v1.sees_team): where accounts are required, a login session or a
        token; in token-free mode the `local` caller, as before, which a request that came through a proxy is not
        (TKT-328, accounts.looks_proxied). The caller is checked before the name, so
        without credentials every name answers 401, whether or not it has a portrait. Never counted by the rate
        limiter: it is a static file."""
        request_id = new_request_id()
        try:
            auth = api_v1.authenticate(self.headers, request_id, "GET", self.client_address[0],
                                       self.request_version)  # TKT-328: a proxied caller is not `local` here either
            if auth.scope is None:
                if auth.auth is not None and auth.auth.proxied:
                    raise api_v1.no_credentials(auth)  # token-free, but through a proxy: say what to set
                raise api_v1.unauthenticated("sign in to see portraits")
            api_v1.require_password_changed(auth, None)
            if not api_v1.sees_team(auth):
                raise ApiError(403, "this needs the read scope")
        except ApiError as e:
            return self._send(e.status, {"error": e.message}, headers=e.headers)
        except (StoreBusy, StoreUnavailable) as e:
            log(f"database unavailable checking who asks for a portrait (request {request_id}): {type(e).__name__}")
            return self._send(503, {"error": "unavailable: the login can't be checked now; try again"},
                              headers={"Retry-After": "5"})
        except Exception:  # noqa: BLE001 -- details go to server.log under an id, never to the client (TKT-55)
            log(f"internal error {request_id} checking who asks for a portrait:\n{traceback.format_exc().rstrip()}")
            return self._send(500, {"error": "internal error", "id": request_id})
        f = FACES_DIR / name if FACES_DIR and re.fullmatch(r"[a-z0-9][a-z0-9-]*\.jpg", name) else None
        if not f or not f.is_file():
            return self._send(404, {"error": "not found"})
        # Behind a login the browser may keep it for an hour, a shared cache (a proxy, a CDN) never: what one
        # signed-in person fetched must not be handed to the next caller. Token-free: no-store, as always.
        # Cross-Origin-Resource-Policy: another site's page can't embed it (the cookie is SameSite=Lax, which
        # already keeps it off such a request; this also covers token-free mode, where no cookie is needed).
        headers = {"Cross-Origin-Resource-Policy": "same-origin"}
        if auth.auth is not None and auth.auth.via in ("session", "token"):
            return self._send(200, f.read_bytes(), "image/jpeg", headers={**headers, "Vary": "Cookie, Authorization"},
                              cache="private, max-age=3600")
        self._send(200, f.read_bytes(), "image/jpeg", headers=headers)

    def do_HEAD(self):
        """v1 only (TKT-319): a HEAD is the GET of the same path through the same pipeline, once (route, limits,
        authentication, scope, handler; counted as a read like a GET, so it gets around nothing), answered
        without the body. Monitors and proxies probe with HEAD (HAProxy's httpchk does by default). The frozen
        legacy /api and the static files answer as before HEAD existed: 501, before any work."""
        if is_v1(urlparse(self.path).path):
            return self._serve(self._v1, "GET", True)
        self.send_error(501, f"Unsupported method ({self.command!r})")

    def do_POST(self):
        self._serve(self._v1 if is_v1(urlparse(self.path).path) else self._api, "POST")

    def do_PATCH(self):
        self._serve(self._v1 if is_v1(urlparse(self.path).path) else self._api, "PATCH")

    def do_DELETE(self):
        self._serve(self._v1 if is_v1(urlparse(self.path).path) else self._api, "DELETE")

    def do_PUT(self):
        """v1 only (PUT /projects/{key}/workflow). Anything else answers as before PUT existed: 501."""
        if is_v1(urlparse(self.path).path):
            return self._serve(self._v1, "PUT")
        self.send_error(501, f"Unsupported method ({self.command!r})")


def config_warnings():
    """Database settings Lesto runs with but warns about (TKT-120): an ignored or exposed password, weak TLS, and
    (TKT-64) a SQLite database inside a folder that a sync client copies around."""
    found = list(DB_CONFIG.warnings) if DB_CONFIG is not None else []
    mode_warning = dbconfig.config_env_warning(CONFIG_FILE)
    synced = synced_folder_of(DB_PATH) if not EXTERNAL_DB else None
    if synced:
        found.append(f"the database is inside a synced folder ({synced}): a sync client copying a live WAL "
                     "database can corrupt it (ADR-0002). Keep the database on a local disk and point "
                     "LESTO_MIRROR_DIR at the synced folder instead")
    if PUBLIC_KIND == publicurl.UNREADABLE:
        found.append("LESTO_PUBLIC_URL is not an http(s) URL; Telegram messages go out without the board link, and "
                     "a login or a token is required as for a public address (TKT-296)")
    if AUTH_SETTING_PROBLEM:
        found.append(AUTH_SETTING_PROBLEM)
    if AUTH_SETTING == "none" and (EXPOSED or REQUIRE_TOKEN):
        found.append("LESTO_AUTH=none is ignored: " + ("the bind is not loopback" if EXPOSED else
                                                       "LESTO_REQUIRE_TOKEN=1 asks for accounts"))
    if TRUSTED_PROXIES_UNREADABLE:
        found.append("LESTO_TRUSTED_PROXIES: not an address or a network, ignored: "
                     + ", ".join(TRUSTED_PROXIES_UNREADABLE))
    found.extend(RATE_LIMIT_PROBLEMS)
    if UMASK_PROBLEM:
        found.append(UMASK_PROBLEM)
    if LOGIN_ALLOW_UNREADABLE:
        found.append("LESTO_LOGIN_ALLOW: not an address or a network, ignored: " + ", ".join(LOGIN_ALLOW_UNREADABLE))
    if any(net.prefixlen == 0 for net in LOGIN_ALLOW):
        found.append("LESTO_LOGIN_ALLOW covers every address, so nothing slows password guessing at one username "
                     "from many addresses and no address is blocked for its failed logins; list only your own "
                     "networks")
    return found + ([mode_warning] if mode_warning else []) + public_warnings()


INSECURE_PUBLIC_URL, BROAD_TRUSTED_PROXIES = "insecure_public_url", "broad_trusted_proxies"
PROXIED_REFUSED = "proxied_requests_refused"


def proxied_findings():
    """TKT-328: token-free mode refused a request in the last hour because it came through a proxy. Not known at
    startup (nothing then can see a proxy), so it is in health only, never in the startup lines."""
    recent = PROXIED_LOG.recent()
    if recent is None:
        return []
    signal, host = recent
    return [(PROXIED_REFUSED,
             f"A request that came through a proxy ({signal}, Host {host}) was answered 401 in the last hour: "
             "this board has no user accounts, and without them only programs on this machine and devices behind "
             "`tailscale serve` are let in. If a reverse proxy is in front of it, set LESTO_PUBLIC_URL to the "
             "address people open and make the first admin (`lesto user add NAME --admin --local`)")]


SETTINGS_FILE_MISSING = "settings_file_missing"


def missing_config_findings():
    """TKT-340: (code, sentence for health, line for the log) when the settings file LESTO_CONFIG_FILE names is
    not there and accounts are required because of it. The health sentence has no path (as data_dir_findings)."""
    if not ACCOUNTS_FOR_MISSING_CONFIG:
        return []
    return [(SETTINGS_FILE_MISSING,
             "The settings file this service was started with does not exist: accounts are required until "
             "`sudo lesto setup` has written one (server.log names the file)",
             f"no settings file at {CONFIG_FILE}: accounts are required until `sudo lesto setup` has written one")]


DATA_DIR_OPEN = "data_dir_open"

# TKT-329: what the server creates is private to the account that runs it. Under the usual umask 022 a pipx or
# checkout install made the data dir 0755 and the database and its snapshots 0644, so another user of the machine
# could read the password and session hashes in them. main() and the terminal commands set this umask before they
# create anything. LESTO_UMASK (octal, e.g. 027 to let the group read) replaces the default; the packaged unit's
# UMask=0077 is the same value. Files and folders that already exist are never chmod'ed: they are the operator's.
PRIVATE_UMASK = 0o077


def parse_umask(value):
    """(umask, problem) for LESTO_UMASK: one to four octal digits, at most 0777. Unset or blank is the private
    default; anything unreadable is the default too, with a sentence for the startup warnings."""
    text = (value or "").strip()
    if not text:
        return PRIVATE_UMASK, None
    if re.fullmatch(r"[0-7]{1,4}", text) and int(text, 8) <= 0o777:
        return int(text, 8), None
    return PRIVATE_UMASK, (f"LESTO_UMASK is not an octal mode mask such as 077 or 027 (found {text[:12]!r}); "
                           "using 077")


UMASK, UMASK_PROBLEM = parse_umask(env("UMASK"))


def set_umask():
    """The process umask for everything created from here on: the data dir, lesto.db, its -wal and -shm,
    snapshots, exports, state.json, the lock file, the mirror's copies. First thing in main() and in the terminal
    commands, before any of them exists. server.log is the exception: 0640 by fchmod (open_log_file, TKT-323)."""
    os.umask(UMASK)


def data_dir_findings():
    """(code, sentence for health, line for the log) for each data folder that exists and lets in more than the
    umask in effect would have given it: any group or other permission bit under the default 077. The folder is
    left as it is; the answer is the operator's `chmod`. A packaged install's data dir is 0750 for the service's
    own group by design (lesto/layout.py data_mode; its settings file is outside the data dir), so there only
    the bits for others count. Looked at on every call: the warning goes when the folder is closed, no restart.
    The health sentence has no path (health is served to every allowed host, TKT-55); the log line has it."""
    if os.name == "nt":
        return []
    packaged = CONFIG_FILE.parent.resolve() != DATA_DIR.resolve()
    found = []
    for folder in dict.fromkeys((DATA_DIR, LOCK_DIR)):
        try:
            mode = stat.S_IMODE(os.stat(folder).st_mode)
        except OSError:
            continue  # not there yet: the server creates it, private
        too_open = mode & UMASK & (0o007 if packaged else 0o077)
        if not too_open:
            continue
        want = mode & ~too_open
        who = "other users of this machine" if too_open & 0o007 else "its group"
        found.append((DATA_DIR_OPEN,
                      f"The data folder can be opened by {who} (mode {mode:04o}); the database and its snapshots "
                      f"hold password and session hashes. {NAME} never changes a folder it did not create: run "
                      f"chmod {want:03o} on it (server.log names the folder)",
                      f"the data folder {folder} can be opened by {who} (mode {mode:04o}); the database and its "
                      f"snapshots in it hold password and session hashes. {NAME} never changes a folder it did not "
                      f"create. Run: chmod {want:03o} {shlex.quote(str(folder))}"))
    return found


def health_findings():
    """(code, sentence) for health's `warnings` and `warning_codes`: how the server is reached (public_findings),
    who can open its data folder (data_dir_findings, TKT-329) and a proxied request that token-free mode refused
    in the last hour (proxied_findings, TKT-328), and a settings file that is missing (missing_config_findings,
    TKT-340)."""
    return (public_findings() + [(code, text) for code, text, _ in data_dir_findings() + missing_config_findings()]
            + proxied_findings())
# TKT-330: LESTO_TEST_SEAMS=1 turns on what only the test suite may use (a weak password hash with
# LESTO_TEST_FAST_HASH=1, extra migration revisions, short lock timeouts). The server still starts, so the suite
# runs, but it says so: one WARNING at startup and this code in health.
TEST_SEAMS_CODE = "test_seams"
TEST_SEAMS_ON = os.environ.get(migrations.TEST_SEAMS_VAR) == "1"
TEST_SEAMS_WARNING = (f"{migrations.TEST_SEAMS_VAR} is set: test-only behaviour is on; never set it on a real "
                      "instance")


def public_findings():
    """What is wrong with how this server is reached (TKT-296), as (code, sentence) pairs computed from the
    settings alone. `insecure_public_url` (TKT-258, ADR-0017 §4): people reach the board over a network and no
    https LESTO_PUBLIC_URL says so, so the session cookie has neither Secure nor the __Host- prefix (a sibling
    host can plant one) and passwords cross the network in the clear. X-Forwarded-Proto is never trusted for
    this: the setting is the only word on it. The server starts all the same; plain LAN use is legitimate."""
    found = []
    if PUBLIC_URL and PUBLIC_KIND != publicurl.LOOPBACK and not secure_cookies():
        found.append((INSECURE_PUBLIC_URL,
                      f"LESTO_PUBLIC_URL ({PUBLIC_URL}) is not https: passwords, session cookies and API tokens "
                      "cross the network unencrypted. Put TLS in front (a reverse proxy or Tailscale serve) and "
                      "set LESTO_PUBLIC_URL=https://..."))
    elif EXPOSED and not secure_cookies():
        what = ("is not set" if not PUBLIC_URL_RAW else
                "names this machine only" if PUBLIC_URL else "is not an http(s) URL")
        found.append((INSECURE_PUBLIC_URL,
                      f"{NAME} listens on {HOST or '*'}, which is reachable from the network, and LESTO_PUBLIC_URL "
                      f"{what}. Set it to the https address people open, so the session cookie is Secure and "
                      "that name is the one answered"))
    broad = publicurl.broad_proxies(TRUSTED_PROXIES)
    if broad:
        found.append((BROAD_TRUSTED_PROXIES,
                      "LESTO_TRUSTED_PROXIES trusts " + ", ".join(broad) + ": wider than a /24 (IPv6: a /64). "
                      "Every address in it can name any client address in X-Forwarded-For, which defeats the "
                      "login throttle. Name the proxy's own address"))
    if TEST_SEAMS_ON:  # not about how the server is reached, but reported the same way (TKT-330)
        found.append((TEST_SEAMS_CODE, TEST_SEAMS_WARNING))
    return found


def public_warnings():
    """The sentences of public_findings(): logged at startup and shown on the board through health's `warnings`."""
    return [text for _, text in public_findings()]


def access_line():
    """The startup report (TKT-296): how this server is reached and whom it trusts, in one line."""
    if PUBLIC_URL:
        public = f"{PUBLIC_URL} ({PUBLIC_URL_PARTS[1]}, {PUBLIC_KIND})"
    else:
        public = "unreadable (treated as public)" if PUBLIC_KIND == publicurl.UNREADABLE else "not set"
    auth = ("accounts (a login or a token)" if TOKENS_REQUIRED else
            "none until the first user exists (token-free on loopback)")
    return (f"access: public URL {public}; bind {HOST or '*'}:{PORT}; auth {auth}; allowed hosts "
            f"{', '.join(sorted(ALLOWED_HOSTS))}; trusted proxies {', '.join(map(str, TRUSTED_PROXIES)) or 'none'}")


# Folders that sync clients own (TKT-64). Only for the warning above: nothing defaults to, prefers or treats any of
# them specially; the mirror is any folder. Marker files mean the same for folders a client syncs from anywhere.
SYNCED_FOLDER_HINTS = ("Library/Mobile Documents", "Library/CloudStorage", "Dropbox", "OneDrive", "Google Drive")
# (name, kind): Syncthing marks a synced folder with a .stfolder directory, Dropbox its synced root with a .dropbox
# file. The kind matters: ~/.dropbox is the Dropbox client's settings *directory*, not a synced folder (Rafael).
SYNCED_FOLDER_MARKERS = ((".stfolder", "dir"), (".dropbox", "file"))


def synced_folder_of(path):
    """The synced folder holding `path` (by its real location), or None."""
    p = Path(path).expanduser().resolve()
    home = Path.home().resolve()
    for hint in SYNCED_FOLDER_HINTS:
        root = home / hint
        if p == root or root in p.parents:
            return hint
    for parent in p.parents:
        if any((parent / name).is_dir() if kind == "dir" else (parent / name).is_file()
               for name, kind in SYNCED_FOLDER_MARKERS):
            return parent.name or str(parent)
    return None


def db_in_mirror_problem():
    """Why the SQLite database can't live where it is, or None: inside LESTO_MIRROR_DIR, where its own copies go."""
    m = mirror_dir()
    if EXTERNAL_DB or not m:
        return None
    db, mirror = DB_PATH.expanduser().resolve(), m.resolve()
    if db == mirror or mirror in db.parents:
        return (f"the database {DB_PATH.name} is inside LESTO_MIRROR_DIR: a live WAL database must not sit in the "
                "folder its copies go to (ADR-0002). Keep the database on a local disk and point LESTO_MIRROR_DIR "
                "at another folder")
    return None


def started_from_terminal():
    """True when a person ran the server (bin/start) in a terminal, so a busy port or a held instance lock is
    answered at once (TKT-177); False for a service, which keeps the 60 s back-off of TKT-5.

    The TTY decides first: launchd, a systemd unit, cron and nohup-with-redirect give stdin /dev/null or a pipe.
    systemd's INVOCATION_ID alone proves nothing, because every process below a unit inherits it, and a desktop
    terminal (GNOME Terminal, a tmux started by a user unit) is one (TKT-280). With a TTY and INVOCATION_ID, only
    the unit's own process is a service (a unit with StandardInput=tty): systemd 248+ names it in SYSTEMD_EXEC_PID,
    which is this process (bin/start and `lesto serve` exec the server) or its parent. In a terminal that variable
    names the terminal emulator, some ancestor further up. An older systemd doesn't set it; then a TTY means a
    person."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
    except (OSError, ValueError):
        return False
    if not os.environ.get("INVOCATION_ID"):
        return True
    return os.environ.get("SYSTEMD_EXEC_PID", "").strip() not in (str(os.getpid()), str(os.getppid()))


def client_url(host, port):
    """The URL a client on this machine uses for a server bound to host:port (every interface: loopback)."""
    h = (host or "").strip().strip("[]")
    h = "127.0.0.1" if h in ("", "0.0.0.0", "::") else h
    return f"http://[{h}]:{port}" if ":" in h else f"http://{h}:{port}"


def client_setting_line(host, port):
    """TKT-177 (architect's ruling): LESTO_URL is the clients' only setting, so a server on a non-default port or
    a non-loopback host says what to set. None for the default 127.0.0.1:7777, which the clients assume."""
    if port == 7777 and is_loopback(host):
        return None
    return f"clients: export LESTO_URL={client_url(host, port)}"


def install_kind():
    """lesto.layout's name for this install: checkout, zip, venv or other. Only the wording of a hint hangs on it,
    so a failure to tell is "other", never an error at startup."""
    try:
        return layout.detect().kind
    except Exception:
        return "other"


def restart_command():
    """What restarts this install's service, for the "already running" hints (TKT-334): bin/restart exists only in
    a checkout; a packaged install (the zip, or pip in a venv) has `lesto service`. None when neither is known to
    apply (the system Python): the hint then names no command."""
    return {"checkout": "bin/restart", "zip": "sudo lesto service restart",
            "venv": "sudo lesto service restart"}.get(install_kind())


def restarts_it():
    """" (<command> restarts it)" for the terminal hints. A venv is also what pipx makes, which is nobody's
    service, so a packaged install says "the service"."""
    command = restart_command()
    if command is None:
        return ""
    return f" ({command} restarts it)" if command == "bin/restart" else f" ({command} restarts the service)"


def busy_port_hint(e):
    """The busy-port line for a terminal (TKT-177). The common case is this install's own Lesto, already running;
    a second instance needs its own port *and* its own data dir, or it would stop at the instance lock."""
    alt = 7788 if PORT != 7788 else 7789
    start = "bin/start" if install_kind() == "checkout" else "lesto serve"
    return (f"cannot listen on {HOST}:{PORT} ({e.strerror}). If that's this {NAME}, it is already running at "
            f"{client_url(HOST, PORT)}{restarts_it()}. To run a second instance beside it: "
            f"LESTO_PORT={alt} LESTO_DATA_DIR=/some/other/dir {start}, then export "
            f"LESTO_URL={client_url(HOST, alt)} for the CLI and MCP. Exiting now.")


def busy_port_service_line(e):
    """The busy-port line of a server that a service manager started (no terminal). It is written before the
    60 s wait, and before the database is touched."""
    command = restart_command()
    how = ("Use bin/restart, not install-service, to restart." if command == "bin/restart"
           else f"Use `{command}` to restart the service." if command else "Stop the other process first.")
    return (f"cannot listen on {HOST}:{PORT} ({e.strerror}); another {NAME} instance is probably running. {how} "
            "Exiting in 60s.")


def instance_lock_hint():
    """The instance-lock refusal for a terminal (TKT-177): this data dir's server is already running."""
    return (f"another {NAME} server is using {LOCK_DIR} ({INSTANCE_LOCK.name} is locked): this data dir's {NAME} "
            f"is already running{restarts_it()}. To run a second instance beside it, give it its own "
            f"LESTO_DATA_DIR and LESTO_PORT. Touching nothing. Exiting now.")


def main():
    """The startup order of ADR-0010 §4 (extends ADR-0003): config checks, bind, instance lock, integrity check
    and auto-restore, schema (adopt, compare, pre-flight, pre-migrate snapshot, upgrade), then serve."""
    # The umask before anything is created (TKT-329): 077 unless LESTO_UMASK says otherwise. It creates and
    # reads nothing, so the order below is unchanged.
    set_umask()
    # 0. Service mode: the server's own log file (TKT-314). Before every other step, so each line of this start,
    # refusals included, is in server.log as before; it opens nothing but the log, and the order below is unchanged.
    open_own_log()
    # 1. Configuration checks, before the bind.
    if EXPOSED and not ALLOW_REMOTE:  # TKT-57: never publish an unauthenticated board by accident
        log(EXPOSED_REFUSAL)
        return 2
    if CONFIG_PROBLEM:  # TKT-120: a database setting we refuse, a missing driver, a backend not built yet
        log(f"database configuration: {CONFIG_PROBLEM}. Exiting in {FAILURE_BACKOFF:g}s.")
        time.sleep(FAILURE_BACKOFF)
        return 2
    inside = db_in_mirror_problem()
    if inside:  # TKT-64: a live WAL database in the folder its copies go to (ADR-0002)
        log(f"{inside}. Exiting in {FAILURE_BACKOFF:g}s.")
        time.sleep(FAILURE_BACKOFF)
        return 2
    if PUBLIC_NAME_REFUSAL:  # TKT-296: a public name without accounts would hand the board to any visitor
        log(f"{PUBLIC_NAME_REFUSAL}. Exiting in {FAILURE_BACKOFF:g}s.")
        time.sleep(FAILURE_BACKOFF)
        return 2
    telegram_problem = load_telegram_settings()
    if telegram_problem:  # TKT-231: an exposed or unusable bot token file is refused like the password file
        log(f"{telegram_problem}. Exiting in {FAILURE_BACKOFF:g}s.")
        time.sleep(FAILURE_BACKOFF)
        return 2
    for warning in config_warnings():
        log(f"WARNING: {warning}")
    for _, _, line in data_dir_findings():  # TKT-329: an existing data folder others can open; never chmod'ed
        log(f"WARNING: {line}")
    for _, _, line in missing_config_findings():  # TKT-340: the service's settings file is not there
        log(f"WARNING: {line}")
    if not migrations.sqlite_ok():
        need = ".".join(map(str, migrations.SQLITE_MIN))
        log(f"SQLite {sqlite3.sqlite_version} is too old; {NAME} needs {need} or newer. Exiting in "
            f"{FAILURE_BACKOFF:g}s.")
        time.sleep(FAILURE_BACKOFF)
        return 2
    # 2. Bind first: a duplicate instance must exit before it touches the DB or takes snapshots.
    try:
        httpd = BoundedServer((HOST, PORT), Handler)
    except OSError as e:
        if started_from_terminal():  # TKT-177: a person at a terminal gets the answer now, not in 60 s
            log(busy_port_hint(e))
            return 1
        log(busy_port_service_line(e))
        time.sleep(60)  # TKT-5: launchd/systemd restart us; don't crash-loop every 5s
        return 1
    # 3. One server per data dir, then the legacy rename and the integrity check (inside init_db).
    lock = take_instance_lock()
    if lock is None:
        httpd.server_close()
        if started_from_terminal():  # TKT-177: the same answer now, not after a 60 s wait
            log(instance_lock_hint())
            return 1
        log(f"another {NAME} server is using {LOCK_DIR} ({INSTANCE_LOCK.name} is locked); "
            f"touching nothing. Exiting in {FAILURE_BACKOFF:g}s.")
        time.sleep(FAILURE_BACKOFF)
        return 1
    if EXPOSED:
        log(EXPOSED_WARNING)
        if not secure_cookies():
            log(PLAIN_HTTP_WARNING)
    log(auth_mode_line())
    log(access_line())
    threading.Thread(target=token_use_loop, daemon=True, name="lesto-token-uses").start()
    if EXTERNAL_DB:  # PostgreSQL (TKT-121): connect, check, lease and migrate after the bind, while serving 503s
        return serve_external(httpd, lock)
    try:
        init_db()
    except migrations.MigrationFailed as e:
        # The failed revision rolled back: the data is intact at the previous revision. Never restore over it.
        # Close the socket so health checks see the server down, back off, and let launchd retry.
        log(f"database migration failed: {e}\n{traceback.format_exc().rstrip()}")
        httpd.server_close()
        log(f"not serving; the database is unchanged at {e.from_revision or 'empty'}. Exiting in "
            f"{FAILURE_BACKOFF:g}s.")
        time.sleep(FAILURE_BACKOFF)
        return 1
    threading.Thread(target=backup_loop, daemon=True).start()
    start_notifier()
    log(f"{NAME} {__version__} running at http://{HOST}:{PORT}  (db: {DB_CONFIG}, schema: {SCHEMA_STATE.state} "
        f"{SCHEMA_STATE.revision})")
    announce_accounts()
    if line := client_setting_line(HOST, PORT):
        log(line)
    stop_on_signals(httpd)
    try:
        httpd.serve_forever()
    finally:
        ignore_stop_signals()   # first: no signal reaches the steps below, and none kills the exit after them
        stop_notifier()  # before the shutdown snapshot, so it holds the last cursor
        flush_token_uses_now(force=True)  # before the shutdown snapshot, so it holds them
        if _dirty.is_set():
            after = []
            with _write_lock:
                make_backup("shutdown", after)
            run_after(after)   # the mirror copy outside the lock, before the mirror is released below
        if SCHEMA_STATE.serving:
            with _write_lock:  # no write after the head is read: the sidecar holds the final head (A.4)
                write_state("shutdown")
            if MIRROR_DIR:
                release_mirror()   # after the last snapshot reached it (TKT-113)
        lock.close()


# ---------------------------------------------------------------- lesto db (ADR-0010 §4)

def db_main(argv):
    """`lesto db current|history|upgrade [--sql]|stamp`, on this instance's database (LESTO_DB, the data dir and
    config.env, exactly as the server finds it). Exit 0: done or nothing to do; 1: failed; 2: refused."""
    set_umask()  # TKT-329: a snapshot, a restored database or a new data dir is private, as the server's
    import argparse
    if argv[:1] == ["copy"]:  # its own --from/--to, not this instance's database or config (TKT-124)
        from lesto.storage import dbcopy
        return dbcopy.main(argv[1:], data_dir=DATA_DIR)
    p = argparse.ArgumentParser(prog="lesto db", description=(
        f"Schema migrations for {NAME}'s database (Alembic). The server runs `upgrade` by itself at startup "
        "unless LESTO_AUTO_MIGRATE=0."))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("current", help="the database's revision and state")
    sub.add_parser("history", help="the revisions this code knows")
    up = sub.add_parser("upgrade", help="migrate to head (pre-migrate snapshot first), or print the SQL")
    up.add_argument("--sql", action="store_true", help="print the DDL for review instead of running it")
    up.add_argument("--url", help="with --sql: render for this database URL's dialect (no connection made)")
    st = sub.add_parser("stamp", help="set the recorded revision without running anything (guarded)")
    st.add_argument("revision")
    st.add_argument("--force", action="store_true", help="required: stamping can hide a missing migration")
    sub.add_parser("copy", help="copy a stopped instance into a new database, SQLite <-> PostgreSQL, verified "
                                "(lesto db copy --help)")
    a = p.parse_args(argv)
    if CONFIG_PROBLEM:
        print(f"refusing: database configuration: {_scrub(CONFIG_PROBLEM)}", file=sys.stderr)
        return 2
    from lesto.storage.migrations.config import make_config

    if a.cmd == "history":
        from alembic import command
        command.history(make_config(stdout=sys.stdout))
        return 0
    if EXTERNAL_DB:
        try:
            return db_main_external(a)
        finally:
            STORE.engine.dispose()

    kind, rev = migrations.inspect_sqlite(DB_PATH)
    head = migrations.head_revision()
    if a.cmd == "current":
        if kind in ("foreign", "multiple"):
            state = "unknown"
        elif kind == "legacy":
            state = "pending (pre-Alembic: verified and stamped 0001_baseline at the next start or upgrade)"
        elif rev == head:
            state = "current"
        elif rev is not None and not migrations.known_revision(rev):
            state = "newer"
        else:
            state = "pending"
        print(f"database: {DB_PATH}\nrevision: {rev or ('none (' + kind + ')')}\nhead:     {head}\nschema:   {state}")
        return 0

    if a.cmd == "upgrade" and a.sql:
        from alembic import command
        url = a.url or migrations.sqlite_url(DB_PATH)
        # From where this database is (a pre-Alembic one gets stamped 0001 first); from base for another URL.
        start = None if a.url else {"alembic": rev, "legacy": migrations.baseline.REVISION}.get(kind)
        if start == head:
            print(f"-- {DB_PATH.name} is at head ({head}): nothing to do")
            return 0
        command.upgrade(make_config(url=url, stdout=sys.stdout), f"{start}:head" if start else "head", sql=True)
        return 0

    if a.cmd == "upgrade":
        try:
            state = ensure_schema(auto_migrate=True)
        except migrations.MigrationFailed as e:
            log(f"database migration failed: {e}; the database is unchanged at {e.from_revision or 'empty'}")
            return 1
        print(f"schema: {state.state} {state.revision or ''}" + (f" ({state.reason})" if state.reason else ""))
        return 0 if state.serving else 2

    # stamp: guarded
    if not a.force:
        print(f"refusing: `lesto db stamp {a.revision}` records a revision without running it. Add --force if the "
              "schema really is at that revision (e.g. after a hand-applied `upgrade --sql`).", file=sys.stderr)
        return 2
    if kind in ("empty", "foreign"):
        print(f"refusing: {DB_PATH} is not a {NAME} database ({kind})", file=sys.stderr)
        return 2
    if not migrations.known_revision(a.revision):
        print(f"refusing: {a.revision} is not a revision this code knows (`lesto db history`)", file=sys.stderr)
        return 2
    lock = take_instance_lock()
    if lock is None:
        print(f"refusing: a {NAME} server is running on {DB_PATH.parent}; stop it first", file=sys.stderr)
        return 2
    try:
        with migrations.migration_lock(MIGRATE_LOCK):
            migrations.stamp(DB_PATH, a.revision)
    finally:
        lock.close()
    log(f"stamped {DB_PATH.name} {a.revision} (was {rev or kind}) by hand")
    return 0


def db_main_external(a):
    """`lesto db current|upgrade [--sql]|stamp` on a server database (TKT-121): the same states and guards, with the
    lease standing in for the instance lock and Alembic's migrate lock in env.py."""
    from alembic import command

    from lesto.storage.migrations.config import make_config

    def err(line):
        print(_scrub(line), file=sys.stderr)

    url = engines.postgres_url(DB_CONFIG).render_as_string(hide_password=False)
    head = migrations.head_revision()
    try:
        if a.cmd == "upgrade" and a.sql and a.url:
            command.upgrade(make_config(url=a.url, stdout=sys.stdout), "head", sql=True)
            return 0
        kind, rev = migrations.inspect_postgres(STORE.engine)
        if a.cmd == "current":
            if kind in ("foreign", "multiple"):
                state = "unknown"
            elif rev == head:
                state = "current"
            elif rev is not None and not migrations.known_revision(rev):
                state = "newer"
            else:
                state = "pending"
            print(f"database: {DB_CONFIG.describe()}\nrevision: {rev or ('none (' + kind + ')')}\nhead:     {head}\n"
                  f"schema:   {state}")
            return 0
        if a.cmd == "upgrade" and a.sql:
            if rev == head:
                print(f"-- the database is at head ({head}): nothing to do")
                return 0
            command.upgrade(make_config(url=url, stdout=sys.stdout), f"{rev}:head" if rev else "head", sql=True)
            return 0
        pgserver.server_checks(STORE.engine)  # the version and pooler rules hold for the migration lock too
        if a.cmd == "upgrade":
            try:
                state = ensure_schema(auto_migrate=True)
            except migrations.MigrationFailed as e:
                log(f"database migration failed: {e}; the database is unchanged at {e.from_revision or 'empty'}")
                return 1
            print(f"schema: {state.state} {state.revision or ''}" + (f" ({state.reason})" if state.reason else ""))
            return 0 if state.serving else 2
        # stamp: guarded, as on SQLite
        if not a.force:
            err(f"refusing: `lesto db stamp {a.revision}` records a revision without running it. Add --force if "
                "the schema really is at that revision (e.g. after a hand-applied `upgrade --sql`).")
            return 2
        if kind in ("empty", "foreign"):
            err(f"refusing: the database is not a {NAME} database ({kind})")
            return 2
        if not migrations.known_revision(a.revision):
            err(f"refusing: {a.revision} is not a revision this code knows (`lesto db history`)")
            return 2
        lease = pgserver.Lease(STORE.engine, engines.lock_keys(STORE.engine)["lease"], log=log)
        try:
            if not lease.acquire():
                err(f"refusing: a {NAME} server holds this database's lease; stop it first")
                return 2
            command.stamp(make_config(url=url, stdout=io.StringIO()), a.revision)
        finally:
            lease.release()
        log(f"stamped the database {a.revision} (was {rev or kind}) by hand")
        return 0
    except pgserver.Refused as e:
        err(f"refusing: {e}")
        return 2
    except Exception as e:  # noqa: BLE001
        if not engines.is_unavailable(e):
            raise
        err(f"database unreachable: {_first_line(e)}")
        return 1


# ---------------------------------------------------------------- lesto token --local (TKT-84: the bootstrap)

def token_main(argv):
    """`lesto token create|list|revoke --local`: tokens written straight into this instance's database (the one
    `lesto db` and the server find: LESTO_DB / LESTO_DATABASE_URL, the data dir, config.env), not over HTTP.

    The bootstrap: with tokens required, the first admin token can't come from the API. --local needs no token
    because it needs more than one: it opens the database itself, which takes the database file or its
    credentials, i.e. the server's own trust. It works while the server runs (one short write transaction; WAL and
    busy_timeout on SQLite, MVCC on PostgreSQL) and never migrates: the schema must be at head. The secret goes to
    stdout once and nowhere else; nothing is logged. Exit 0: done; 1: failed; 2: refused."""
    set_umask()  # TKT-329: a snapshot, a restored database or a new data dir is private, as the server's
    import argparse
    p = argparse.ArgumentParser(prog="lesto token", description=(
        f"API tokens written directly into {NAME}'s database (--local), for the first admin token when the server "
        "requires tokens, or to revoke one when no admin token is left. Without --local, `lesto token` talks to "
        "the server's API (that needs an admin token or token-free mode)."))
    sub = p.add_subparsers(dest="cmd", required=True)
    cr = sub.add_parser("create", help="create a token and print its secret once")
    cr.add_argument("name", help="the token's name; it becomes the principal on everything the token does")
    cr.add_argument("--scope", required=True, choices=api_v1.SCOPES)
    cr.add_argument("--expires", metavar="RFC3339", help="e.g. 2027-01-31T00:00:00Z (default: never)")
    cr.add_argument("--as", dest="actor", metavar="NAME", help="recorded as the creating agent")
    cr.add_argument("--user", metavar="USERNAME", help="the token acts as this user, never with more than the "
                    "user's role allows (default: a service token whose principal is its name)")
    ls = sub.add_parser("list", help="the tokens (never their secrets)")
    ls.add_argument("--json", action="store_true", help="one JSON array, for a program: id, name, scope, state "
                    "(live, expired or revoked), created_at, expires_at, revoked_at, last_used_at")
    rv = sub.add_parser("revoke", help="revoke a token by id (effective on its next request)")
    rv.add_argument("id", type=int)
    for sp in sub.choices.values():
        sp.add_argument("--local", action="store_true", required=True,
                        help="write to this instance's database directly (no server, no token)")
    a = p.parse_args(argv)

    def refuse(line):
        print(f"refusing: {_scrub(line)}", file=sys.stderr)
        return 2

    if CONFIG_PROBLEM:
        return refuse(f"database configuration: {CONFIG_PROBLEM}")
    expires = None
    if a.cmd == "create":
        name = a.name.strip()
        if not name or len(name) > 100:
            return refuse("the name must be 1-100 characters")
        if name.lower() == "local":
            return refuse("'local' is reserved for token-free mode; pick another name")
        if a.expires:
            try:
                expires = api_v1.parse_rfc3339(a.expires)
            except ValueError:
                return refuse("--expires must be an RFC 3339 timestamp, e.g. 2027-01-31T00:00:00Z")
            if expires <= datetime.now(timezone.utc):
                return refuse("--expires must be in the future")
    try:
        kind, rev = migrations.inspect_postgres(STORE.engine) if EXTERNAL_DB else migrations.inspect_sqlite(DB_PATH)
        if (kind, rev) != ("alembic", migrations.head_revision()):
            return refuse(f"the database is not at the current schema ({rev or kind}); start the server once or run "
                          "`lesto db upgrade` first")
        ctx = RequestContext(principal="local", agent=(getattr(a, "actor", None) or "").strip() or "lesto token --local",
                             request_id=f"token-local-{os.getpid()}")
        if a.cmd == "create":
            secret = api_v1.new_secret()
            with STORE.write(ctx) as tx:
                owner = accounts.find_user(tx, a.user) if a.user else None
                if owner is None:  # one namespace of principals (ADR-0017): not a reserved name, not a username
                    accounts.check_service_token_name(name)
                    accounts.check_token_name_free(tx, name)
                tid = tx.tokens.create(name, api_v1.token_hash(secret), a.scope, ctx.principal, now(), expires,
                                       ctx.agent, user_id=owner["id"] if owner else None)
                accounts.record_token_created(tx, next(r for r in tx.tokens.list() if r["id"] == tid),
                                              owner["username"] if owner else None, now())
            print(f"created token {tid} '{name}' ({a.scope}) in {DB_CONFIG.describe() if EXTERNAL_DB else DB_PATH}. "
                  "The secret is shown only now; keep it in LESTO_TOKEN:", file=sys.stderr)
            print(secret)
        elif a.cmd == "list":
            with STORE.read(ctx) as tx:
                rows = tx.tokens.list()
            at = datetime.now(timezone.utc)

            def state_of(r):  # one rule for the table and for --json: the server's own (api_v1.token_live)
                return "revoked" if r["revoked_at"] else "live" if api_v1.token_live(r, at) else "expired"
            if a.json:  # for install.sh (TKT-336): a name can hold anything, so a program never reads the table
                print(json.dumps([{"id": r["id"], "name": r["name"], "scope": r["scope"], "state": state_of(r),
                                   "created_at": r["created_at"], "expires_at": r["expires_at"],
                                   "revoked_at": r["revoked_at"], "last_used_at": r["last_used_at"]}
                                  for r in rows], default=str))
                return 0
            for r in rows:
                state = state_of(r)
                print(f"{r['id']:>4}  {r['name']:<24} {r['scope']:<6} {state:<8} created {r['created_at']}  "
                      f"last used {r['last_used_at'] or '-'}  expires {r['expires_at'] or 'never'}")
        else:
            with STORE.write(ctx) as tx:
                row = next((r for r in tx.tokens.list() if r["id"] == a.id), None)
                done = row is not None and tx.tokens.revoke(a.id, now())
                if done:
                    accounts.record_token_revoked(tx, row, api_v1.token_owners(tx).get(a.id), now())
            if not done:
                print(f"error: no live token with id {a.id}", file=sys.stderr)
                return 1
            print(f"revoked token {a.id}", file=sys.stderr)
        return 0
    except accounts.AccountError as e:
        return refuse(e.message)
    except (StoreBusy, StoreUnavailable) as e:
        print(f"error: the database is busy or unreachable ({e}); try again", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 -- one line: a driver's later lines quote bound parameters (the hash)
        print(f"error: {_scrub(_first_line(e))}", file=sys.stderr)
        return 1
    finally:
        STORE.engine.dispose()


def user_main(argv):
    """`lesto user add|passwd|disable|enable|list --local` (TKT-243, ADR-0017 §7): accounts written straight into
    this instance's database, like `lesto token --local` and with the same trust (the database file or its
    credentials). The first admin comes from here, and so does a locked-out admin's new password. It works while
    the server runs and never migrates. A password is asked for twice at the terminal, or read from the first line
    of standard input with --password-stdin; it is never an argument, never printed and never logged.
    Exit 0: done; 1: failed; 2: refused."""
    set_umask()  # TKT-329: a snapshot, a restored database or a new data dir is private, as the server's
    import argparse
    import getpass
    p = argparse.ArgumentParser(prog="lesto user", description=(
        f"User accounts written directly into {NAME}'s database (--local): the first admin, a new password for a "
        "locked-out admin, disabling a user. Users are disabled, never deleted. Once a user exists, the board and "
        "the API need a login or a token."))
    sub = p.add_subparsers(dest="cmd", required=True)
    ad = sub.add_parser("add", help="create a user")
    ad.add_argument("username", help=f"ASCII letters, digits, '.', '_' and '-', at most {accounts.USERNAME_MAX}; "
                                     "it can't be changed later")
    role = ad.add_mutually_exclusive_group()
    role.add_argument("--admin", action="store_true", help="the same as --role admin")
    role.add_argument("--role", choices=accounts.ROLES, help="viewer reads, member writes, admin administers "
                                                             "(default: member)")
    ad.add_argument("--display-name", default="", metavar="NAME")
    pw = sub.add_parser("passwd", help="set a user's password; ends their sessions")
    pw.add_argument("username")
    pw.add_argument("--revoke-tokens", action="store_true",
                    help="also revoke the user's API tokens, in the same step (after a suspected leak)")
    for sp in (ad, pw):
        sp.add_argument("--password-stdin", action="store_true",
                        help="read the password from the first line of standard input instead of asking")
        sp.add_argument("--must-change", action="store_true",
                        help="a one-time password: the user must change it at the next login")
    sub.add_parser("disable", help="disable a user; ends their sessions and stops their tokens").add_argument(
        "username")
    sub.add_parser("enable", help="enable a disabled user").add_argument("username")
    sub.add_parser("list", help="the users (never their password hashes)")
    for sp in sub.choices.values():
        sp.add_argument("--local", action="store_true", required=True,
                        help="write to this instance's database directly (no server, no login)")
    a = p.parse_args(argv)

    def refuse(line):
        print(f"refusing: {_scrub(line)}", file=sys.stderr)
        return 2

    def read_password():
        if a.password_stdin:
            return sys.stdin.readline().rstrip("\r\n")
        if not sys.stdin.isatty():
            raise accounts.AccountError("invalid", "no terminal to ask for the password: use --password-stdin")
        first = getpass.getpass(f"Password for {a.username} (at least {accounts.PASSWORD_MIN_CHARS} characters): ")
        if getpass.getpass("Again: ") != first:
            raise accounts.AccountError("invalid", "the two passwords differ")
        return first

    if CONFIG_PROBLEM:
        return refuse(f"database configuration: {CONFIG_PROBLEM}")
    where = DB_CONFIG.describe() if EXTERNAL_DB else DB_PATH
    try:
        if a.cmd == "add":
            accounts.check_username(a.username)
        kind, rev = migrations.inspect_postgres(STORE.engine) if EXTERNAL_DB else migrations.inspect_sqlite(DB_PATH)
        if (kind, rev) != ("alembic", migrations.head_revision()):
            return refuse(f"the database is not at the current schema ({rev or kind}); start the server once or run "
                          "`lesto db upgrade` first")
        ctx = RequestContext(principal="local", agent="lesto user --local", request_id=f"user-local-{os.getpid()}")
        if a.cmd == "list":
            with STORE.read(ctx) as tx:
                rows = tx.users.list()
            for r in rows:
                state = "disabled" if r["disabled_at"] else "active"
                print(f"{r['username']:<24} {r['role']:<6} {state:<8} created {r['created_at']}  password changed "
                      f"{r['password_changed_at']}{'  (must change)' if r['must_change_password'] else ''}")
            return 0
        made = False
        if a.cmd in ("add", "passwd"):
            if a.cmd == "passwd":
                with STORE.read(ctx) as tx:
                    accounts.find_user(tx, a.username)  # before asking for a password
            password_hash = accounts.hash_password(accounts.check_password(read_password()))  # outside the write
        with STORE.write(ctx) as tx:
            if a.cmd == "add":
                role_name = "admin" if a.admin else (a.role or "member")
                accounts.create_user(tx, a.username, password_hash, role_name, now(), display_name=a.display_name,
                                     must_change_password=a.must_change)
                done = f"created user '{a.username}' ({role_name}) in {where}"
                made = True
            else:
                user = accounts.find_user(tx, a.username)
                if a.cmd == "passwd":
                    revoked = accounts.set_password(tx, user, password_hash, now(), must_change=a.must_change,
                                                    revoke_tokens=a.revoke_tokens)
                    done = f"password of '{user['username']}' changed; their sessions ended" + (
                        f" and {revoked} token(s) were revoked" if a.revoke_tokens else
                        "; their tokens still work (--revoke-tokens revokes them too)")
                else:
                    changes = accounts.set_disabled(tx, user, a.cmd == "disable", now())
                    accounts.record_user_updated(tx, tx.users.by_id(user["id"]), changes, now())
                    done = (f"disabled '{user['username']}'; their sessions ended and their tokens stop working"
                            if a.cmd == "disable" else f"enabled '{user['username']}'")
        if made:
            note_users_exist()
        print(done, file=sys.stderr)
        return 0
    except accounts.AccountError as e:
        if e.kind == "not_found":
            print(f"error: {e.message}", file=sys.stderr)
            return 1
        return refuse(e.message)
    except (StoreBusy, StoreUnavailable) as e:
        print(f"error: the database is busy or unreachable ({e}); try again", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 -- one line: a driver's later lines quote bound parameters (the hash)
        print(f"error: {_scrub(_first_line(e))}", file=sys.stderr)
        return 1
    finally:
        STORE.engine.dispose()


def restore_main(argv):
    """`lesto restore [SNAPSHOT]` (TKT-174): list the snapshots, or put one back as this instance's SQLite database
    (LESTO_DB, the data dir and config.env, exactly as the server finds them). The work is lesto/storage/restore.py,
    stdlib only; the server must be stopped. Exit 0: done or listed; 1: failed; 2: refused."""
    set_umask()  # TKT-329: a snapshot, a restored database or a new data dir is private, as the server's
    from lesto.storage import restore
    if CONFIG_PROBLEM:
        print(f"refusing: database configuration: {_scrub(CONFIG_PROBLEM)}", file=sys.stderr)
        return 2
    if EXTERNAL_DB:
        print(f"refusing: {NAME} restores SQLite snapshots only; a server database is restored with its own tools "
              "(pg_restore, your provider's snapshots): docs/operations/postgres.md", file=sys.stderr)
        return 2
    return restore.main(argv, db_path=DB_PATH, data_dir=DATA_DIR, lock_path=INSTANCE_LOCK, backup_dir=BACKUP_DIR,
                        mirror_dir=mirror_dir(), host=HOST, port=PORT)


def instance_main():
    """`lesto instance` (TKT-265): this instance's lock file and configured port, resolved as the server resolves
    them, for bin/restart. Reads only. Exit 0, or 2 for a setting the server would refuse to start with."""
    if CONFIG_PROBLEM:
        print(f"refusing: database configuration: {_scrub(CONFIG_PROBLEM)}", file=sys.stderr)
        return 2
    print(f"lock={INSTANCE_LOCK}")
    print(f"port={PORT}")
    return 0


def snapshot_main(argv):
    """`lesto snapshot [--reason NAME]` (TKT-210, ADR-0013 §6 step 5): an offline copy of this instance's SQLite
    database into its snapshot folder (LESTO_DB, the data dir and config.env, exactly as the server finds them).
    The work is lesto/storage/snapshot.py, stdlib only; the server must be stopped. A server database has no file
    to copy: exit 0 with a note, the operator takes their own (ADR-0010 §6). Exit 0: done; 1: failed; 2: refused."""
    set_umask()  # TKT-329: a snapshot, a restored database or a new data dir is private, as the server's
    from lesto.storage import snapshot
    if CONFIG_PROBLEM:
        print(f"refusing: database configuration: {_scrub(CONFIG_PROBLEM)}", file=sys.stderr)
        return 2
    if EXTERNAL_DB:
        print(f"no snapshot taken: {NAME} snapshots its own SQLite file only; a server database "
              f"({DB_CONFIG.describe()}) is backed up with its own tools (pg_dump, your provider's snapshots): "
              "docs/operations/postgres.md", file=sys.stderr)
        return 0
    return snapshot.main(argv, db_path=DB_PATH, lock_path=INSTANCE_LOCK, backup_dir=BACKUP_DIR, host=HOST, port=PORT)


if __name__ == "__main__":
    if sys.argv[1:2] == ["db"]:
        sys.exit(db_main(sys.argv[2:]))
    if sys.argv[1:2] == ["restore"]:
        sys.exit(restore_main(sys.argv[2:]))
    if sys.argv[1:2] == ["instance"]:
        sys.exit(instance_main())
    if sys.argv[1:2] == ["snapshot"]:
        sys.exit(snapshot_main(sys.argv[2:]))
    if sys.argv[1:2] == ["token"]:
        sys.exit(token_main(sys.argv[2:]))
    if sys.argv[1:2] == ["user"]:
        sys.exit(user_main(sys.argv[2:]))
    sys.exit(main())
