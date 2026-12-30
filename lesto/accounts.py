"""User accounts: the service layer (TKT-243; ADR-0017 and its amendments). Standard library only.

What lives here, and nowhere else:
- password hashing: hashlib.scrypt where the interpreter has it, else PBKDF2-HMAC-SHA256 (Pythons linked against
  LibreSSL have no scrypt). The stored string names the algorithm and its parameters, so they can be raised and a
  hash is upgraded at the next successful login. A semaphore caps the hashes computed at once.
- the username and password rules, the reserved names and the one namespace of principals (a username is never
  a service token's name, and the other way round). Checked inside the write transaction that creates the row.
- the rules of user administration: users are disabled, never deleted; the last active admin stays one; a
  password change or disabling ends the user's sessions.
- the login throttle (in memory only, reset at a restart) and the client address behind a trusted proxy.
- the session cookie, and the device cookie that marks a browser a user has signed in from (TKT-294).

- the `account.*` security events (TKT-248): every change below writes its event in the caller's write
  transaction, so the API, `lesto user --local` and `lesto token --local` can't forget one.

Nothing here logs, prints or returns a password, a hash or a session id, and no event carries one. The routes are
in lesto/api/v1.py, the `lesto user ... --local` command in server.py; both reach the database only through `tx`
(the Store's repositories).
"""
import base64
import hashlib
import hmac
import ipaddress
import math
import os
import re
import secrets
import threading
import time
from collections import deque, namedtuple
from dataclasses import dataclass
from pathlib import Path

from . import publicurl
from .storage.repos.users import ROLES, UnknownUser, UsernameTaken
from .storage.schema import name_key

ROLE_SCOPES = {"viewer": "read", "member": "write", "admin": "admin"}  # ADR-0017 §2
assert tuple(ROLE_SCOPES) == tuple(ROLES)
_SCOPE_ORDER = ("read", "write", "admin")

USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,59}")  # ASCII, at most 60 characters; immutable once created
USERNAME_MAX = 60
RESERVED_NAMES = frozenset({"local", "web", "system", "anonymous"})  # principals that are not accounts
DISPLAY_NAME_MAX = 100
PASSWORD_MIN_CHARS = 12
PASSWORD_MAX_BYTES = 1024


class AccountError(Exception):
    """A refusal of the service layer. kind: "invalid" (a bad value: field, code), "taken" (the name exists),
    "not_found", "conflict" (a rule: the last admin, not a user)."""

    def __init__(self, kind, message, field=None, code="invalid_value"):
        super().__init__(message)
        self.kind, self.message, self.field, self.code = kind, message, field, code


def invalid(field, code, message):
    return AccountError("invalid", message, field, code)


def role_scope(role):
    return ROLE_SCOPES[role]


def capped_scope(token_scope, role):
    """A user's token never has more than the user's role allows (ADR-0017 §8), checked on every request."""
    ceiling = ROLE_SCOPES[role]
    return token_scope if _SCOPE_ORDER.index(token_scope) <= _SCOPE_ORDER.index(ceiling) else ceiling


# ---------------------------------------------------------------- the rules

def check_username(value, field="username"):
    if not isinstance(value, str) or not USERNAME.fullmatch(value):
        raise invalid(field, "invalid_format", f"{field} must start with a letter or digit and use only ASCII "
                                               f"letters, digits, '.', '_' and '-' (at most {USERNAME_MAX})")
    if name_key(value) in RESERVED_NAMES:
        raise invalid(field, "invalid_value", f"'{value}' is a reserved name; pick another")
    return value


def check_display_name(value, field="display_name"):
    if not isinstance(value, str) or len(value) > DISPLAY_NAME_MAX or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise invalid(field, "too_long" if isinstance(value, str) and len(value) > DISPLAY_NAME_MAX else
                      "invalid_format", f"{field} must be at most {DISPLAY_NAME_MAX} characters, without control "
                                        "characters")
    return value.strip()


def check_password(value, field="password"):
    """Length only (ADR-0017 §3): at least 12 characters, at most 1024 bytes of UTF-8. The message never quotes
    the value."""
    if not isinstance(value, str) or len(value) < PASSWORD_MIN_CHARS:
        raise invalid(field, "invalid_value", f"{field} must be at least {PASSWORD_MIN_CHARS} characters")
    if len(value.encode("utf-8", "surrogatepass")) > PASSWORD_MAX_BYTES:
        raise invalid(field, "too_long", f"{field} must be at most {PASSWORD_MAX_BYTES} bytes")
    return value


def check_role(value, field="role"):
    if value not in ROLES:
        raise invalid(field, "invalid_value", f"{field} must be one of {', '.join(ROLES)}")
    return value


# ---------------------------------------------------------------- password hashing (ADR-0017 §3)

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 17, 8, 1   # OWASP's current scrypt parameters
PBKDF2_ITERATIONS = 600_000                    # OWASP's count for PBKDF2-HMAC-SHA256
SALT_BYTES, KEY_BYTES = 16, 32
_SCRYPT_MAX_N, _PBKDF2_MAX = 2 ** 20, 10_000_000  # a stored hash never makes the server work harder than this
HAVE_SCRYPT = hasattr(hashlib, "scrypt")

_slots = threading.BoundedSemaphore(2)
SLOT_WAIT = 2.0        # seconds a request waits for a hash slot before it is shed (TKT-258)
SHED_RETRY_AFTER = 1   # the Retry-After of that 503
_slot_wait = SLOT_WAIT


class HashBusy(RuntimeError):
    """Too many password hashes are being computed; the caller answers 503 and the client retries."""


class ShedLog:
    """Requests shed because no hash slot came free (TKT-258), reported at most once a minute: the first one at
    once, the others as one count when the minute ends. `log` takes one line; a daemon timer writes the count."""

    def __init__(self, log=None, interval=60.0):
        self.log, self.interval = log, interval
        self._lock = threading.Lock()
        self._count, self._timer = 0, None

    def note(self):
        with self._lock:
            first = self._timer is None
            if first:
                self._count = 0
                self._timer = threading.Timer(self.interval, self._report)
                self._timer.daemon = True
                self._timer.start()
            else:
                self._count += 1
        if first:
            self._say(f"a request that needs a password hash was shed with 503: every hash slot stayed busy for "
                      f"{_slot_wait:g} s (LESTO_HASH_CONCURRENCY). Further ones are counted and reported in "
                      f"{self.interval:g} s")

    def _report(self):
        with self._lock:
            count, self._count, self._timer = self._count, 0, None
        if count:
            self._say(f"{count} more request{'s' if count != 1 else ''} that needed a password hash "
                      f"{'were' if count != 1 else 'was'} shed with 503 in the last {self.interval:g} s: "
                      "the hash slots were busy (LESTO_HASH_CONCURRENCY)")

    def _say(self, line):
        if self.log is not None:
            try:
                self.log(line)
            except Exception:  # a log that fails must not turn a 503 into a 500
                pass


_shed = ShedLog()


# Token-free mode is for a program or a person on this machine (TKT-328, ADR-0017 §6). A request that shows it came
# through a reverse proxy is not that, whatever its Host says: these are the headers a proxy adds, and HTTP/1.0 is
# what nginx's plain `proxy_pass` speaks. `tailscale serve` is the one proxy token-free mode is documented for.
PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Port",
                 "X-Forwarded-Server", "Forwarded", "X-Real-IP", "Via", "CF-Connecting-IP", "True-Client-IP")
FUNNEL_HEADER = "Tailscale-Funnel-Request"  # set by `tailscale funnel`: the request came from the internet
DIRECT_VERSION = "HTTP/1.1"
PROXIED_MESSAGE = ("this request came through a proxy, so it is not treated as this machine's user: set "
                   "LESTO_PUBLIC_URL to the board's address and make the first admin "
                   "(docs/deploy-public-server.md)")


def looks_proxied(headers, request_version, host, public_url_parts):
    """Why a request without credentials must not be the `local` admin of token-free mode: the name of the signal
    (a header's name, or the request line's version), or None when nothing says it was proxied.

    Signals, in this order: Tailscale-Funnel-Request (always refused, whatever the Host: Funnel publishes the board
    to the internet); any of PROXY_HEADERS, present with any value; a request line that isn't HTTP/1.1
    (`request_version`; None when the caller has none, which is no signal). A request with a signal other than
    Funnel's is still token-free when its Host is the tailnet name, as `tailscale serve` sends it: exactly the host
    of LESTO_PUBLIC_URL when that is a *.ts.net name (`public_url_parts`, as publicurl.parse gives it), else any
    *.ts.net name. Header values are never read, so nothing a client sends can turn a refusal into an acceptance
    except the Host, which the allow-list has checked first.

    What this cannot see: a proxy that adds no header, speaks HTTP/1.1 and rewrites Host to a loopback name is
    byte for byte a local program. LESTO_PUBLIC_URL is the defence there."""
    if headers.get(FUNNEL_HEADER) is not None:
        return FUNNEL_HEADER
    signal = next((name for name in PROXY_HEADERS if headers.get(name) is not None), None)
    if signal is None and request_version is not None and request_version != DIRECT_VERSION:
        signal = request_version if re.fullmatch(r"HTTP/\d{1,3}\.\d{1,3}", request_version) else "the HTTP version"
    if signal is None:
        return None
    name = publicurl.split_host(host)[0]
    public_host = public_url_parts[2] if public_url_parts else None
    if public_host and publicurl.is_tailnet(public_host):
        return None if name == public_host else signal
    return None if publicurl.is_tailnet(name) else signal


class ProxiedLog:
    """Requests refused by looks_proxied(), reported at most once per `interval` (an hour): the first at once, the
    next line when a refusal arrives after the interval, with the count of those in between. The line names the
    signal and the Host's name, never a header's value. recent() is what health shows while it is fresh."""

    def __init__(self, log=None, interval=3600.0, clock=time.monotonic):
        self.log, self.interval, self.clock = log, interval, clock
        self._lock = threading.Lock()
        self._logged_at = self._seen_at = None
        self._signal, self._host, self._unreported = None, None, 0

    def note(self, signal, host):
        name = "".join(c if c.isascii() and (c.isalnum() or c in ".-:_") else "?"
                       for c in publicurl.split_host(host)[0])[:80] or "(none)"
        at = self.clock()
        with self._lock:
            self._seen_at, self._signal, self._host = at, signal, name
            due = self._logged_at is None or at - self._logged_at >= self.interval
            if due:
                more, self._unreported, self._logged_at = self._unreported, 0, at
            else:
                self._unreported += 1
        if due and self.log is not None:
            also = f" ({more} more since the last such line)" if more else ""
            try:
                self.log(f"a request that looks proxied ({signal}, Host {name}) was refused the token-free local "
                         f"admin and got 401{also}. If a reverse proxy is in front of this board, set "
                         "LESTO_PUBLIC_URL to the address people open and make the first admin (`lesto user add "
                         "NAME --admin --local`); see docs/deploy-public-server.md. Reported at most once in "
                         f"{self.interval / 60:g} min")
            except Exception:  # a log that fails must not turn a 401 into a 500
                pass

    def recent(self):
        """(signal, host) of the last refusal if it is younger than the interval, else None."""
        with self._lock:
            if self._seen_at is None or self.clock() - self._seen_at >= self.interval:
                return None
            return self._signal, self._host


def configure(concurrency=None, wait=None, log=None, shed_interval=None):
    """How many hashes may run at once (each scrypt takes ~128 MB), how long a request waits for a slot, and where
    the shed requests are reported."""
    global _slots, _slot_wait, _shed
    if concurrency is not None:
        _slots = threading.BoundedSemaphore(max(1, int(concurrency)))
    if wait is not None:
        _slot_wait = float(wait)
    if log is not None or shed_interval is not None:
        _shed = ShedLog(log if log is not None else _shed.log,
                        _shed.interval if shed_interval is None else float(shed_interval))


def _seam(name):
    """Test seams, honoured only with LESTO_TEST_SEAMS=1 (like the storage layer's); never set in production."""
    return os.environ.get("LESTO_TEST_SEAMS") == "1" and os.environ.get(name) == "1"


def _seam_seconds(name):
    if os.environ.get("LESTO_TEST_SEAMS") != "1":
        return 0.0
    try:
        return max(0.0, float(os.environ.get(name) or 0))
    except ValueError:
        return 0.0


def _use_scrypt():
    return HAVE_SCRYPT and not _seam("LESTO_TEST_NO_SCRYPT")


def _current_params():
    """(algorithm, parameters) new hashes are made with."""
    fast = _seam("LESTO_TEST_FAST_HASH")
    if _use_scrypt():
        return "scrypt", ((2 ** 10 if fast else SCRYPT_N), SCRYPT_R, SCRYPT_P)
    return "pbkdf2-sha256", ((1000 if fast else PBKDF2_ITERATIONS),)


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def _derive(algorithm, params, password, salt):
    data = password.encode("utf-8", "surrogatepass")[:PASSWORD_MAX_BYTES]
    slots = _slots
    if not slots.acquire(timeout=_slot_wait):
        _shed.note()
        raise HashBusy("too many logins at once; try again")
    try:
        hold = _seam_seconds("LESTO_TEST_HASH_SECONDS")
        if hold:
            time.sleep(hold)  # test seam: a hash that takes this long, to fill the slots
        if algorithm == "scrypt":
            n, r, p = params
            return hashlib.scrypt(data, salt=salt, n=n, r=r, p=p, dklen=KEY_BYTES, maxmem=128 * n * r * 2 + 2 ** 20)
        return hashlib.pbkdf2_hmac("sha256", data, salt, params[0], dklen=KEY_BYTES)
    finally:
        slots.release()


def hash_password(password):
    """The self-describing string the users table stores: `scrypt$n$r$p$salt$hash` or
    `pbkdf2-sha256$iterations$salt$hash` (base64 salt and hash)."""
    algorithm, params = _current_params()
    salt = secrets.token_bytes(SALT_BYTES)
    key = _derive(algorithm, params, password, salt)
    return "$".join([algorithm, *map(str, params), _b64(salt), _b64(key)])


def _parse(stored):
    """(algorithm, params, salt, key) of a stored hash, or None if it isn't one this code can check."""
    try:
        parts = stored.split("$")
        algorithm = parts[0]
        if algorithm == "scrypt" and len(parts) == 6:
            params = tuple(int(x) for x in parts[1:4])
            n, r, p = params
            if not (2 <= n <= _SCRYPT_MAX_N and n & (n - 1) == 0 and 1 <= r <= 32 and 1 <= p <= 16):
                return None
        elif algorithm == "pbkdf2-sha256" and len(parts) == 4:
            params = (int(parts[1]),)
            if not 1 <= params[0] <= _PBKDF2_MAX:
                return None
        else:
            return None
        return algorithm, params, base64.b64decode(parts[-2], validate=True), base64.b64decode(parts[-1], validate=True)
    except (ValueError, AttributeError, TypeError):
        return None


_dummy = {}


def _dummy_hash():
    """A hash of a random password at today's parameters: what an unknown username is checked against, so it
    costs the same time as a known one."""
    key = _current_params()
    if key not in _dummy:
        _dummy[key] = hash_password(secrets.token_urlsafe(24))
    return _dummy[key]


USERS_MARKER = "users-exist"   # in the data dir: this instance has had a user (ADR-0017 amendment, 2026-12-17)


def leave_users_marker(data_dir):
    """Write the marker that keeps the server out of token-free mode while its database can't be asked. Written by
    the server when it first sees a user, by `lesto user add` and by `lesto db copy`; never deleted by Lesto.
    Returns the path; raises OSError."""
    path = Path(data_dir) / USERS_MARKER
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("this instance has user accounts (written by Lesto; see ADR-0017)\n")
    return path


def warm_up():
    """Make the dummy hash now (the server calls this at startup, in a thread), so the first login with an
    unknown username costs one hash like every other. Never raises."""
    try:
        _dummy_hash()
    except Exception:  # noqa: BLE001 -- verify_password makes it on demand
        pass


def verify_password(password, stored):
    """True if `password` matches the stored hash. stored=None (no such user) does the same work and is False.
    A scrypt hash on an interpreter without scrypt can't be checked: False (unusable_hash() says why)."""
    real = stored is not None
    parsed = _parse(stored) if real else None
    if parsed is None or (parsed[0] == "scrypt" and not HAVE_SCRYPT):
        parsed, real = _parse(_dummy_hash()), False
    algorithm, params, salt, key = parsed
    if not isinstance(password, str):
        password, real = "", False
    if len(password.encode("utf-8", "surrogatepass")) > PASSWORD_MAX_BYTES:
        real = False  # never accepted at set time, so it can't be right; still costs one hash
    got = _derive(algorithm, params, password, salt)
    return hmac.compare_digest(got, key) and real


def unusable_hash(stored):
    """Why a stored hash can't be verified here, or None: for the server log (never the hash itself)."""
    parsed = _parse(stored)
    if parsed is None:
        return "its stored password hash has an unknown format"
    if parsed[0] == "scrypt" and not HAVE_SCRYPT:
        return ("its password hash is scrypt and this Python has no hashlib.scrypt (LibreSSL); reset it with "
                "`lesto user passwd --local`")
    return None


def needs_upgrade(stored):
    """True if the hash was made with another algorithm or weaker parameters than today's."""
    parsed = _parse(stored)
    if parsed is None:
        return False
    algorithm, params = _current_params()
    if parsed[0] != algorithm:
        return algorithm == "scrypt"  # PBKDF2 -> scrypt once the interpreter has it; never the other way
    return any(have < want for have, want in zip(parsed[1], params))


# ---------------------------------------------------------------- user administration (inside a write transaction)

def public_user(row):
    """The user as the API shows it: never the hash, never the row id."""
    return {"username": row["username"], "display_name": row["display_name"], "role": row["role"],
            "disabled": row["disabled_at"] is not None, "disabled_at": row["disabled_at"],
            "must_change_password": bool(row["must_change_password"]), "created_at": row["created_at"],
            "password_changed_at": row["password_changed_at"]}


def service_token_names(tx):
    """The name keys of every service token (no user), revoked ones included: each is a principal in the history.
    Built from the repositories' existing reads; a user's tokens are labels, not principals."""
    owned = {t["id"] for u in tx.users.list() for t in tx.tokens.list_for_user(u["id"])}
    return {name_key(t["name"]) for t in tx.tokens.list() if t["id"] not in owned}


def check_username_free(tx, username):
    """One namespace of principals (ADR-0017 amendment): not a user, not a service token's name, not the
    principal that created a service token. Run inside the write transaction that inserts the user."""
    key = name_key(username)
    if tx.users.by_username_key(key) is not None:
        raise AccountError("taken", f"a user named '{username}' exists", "username")
    if key in service_token_names(tx) or tx.tokens.service_principal_exists(key):
        raise AccountError("taken", f"'{username}' is the name of an API token; a user can't take it", "username")


def check_service_token_name(name, field="name"):
    """A service token's name is its principal in history and events, so it can't be one of the principals that
    are not accounts either (TKT-330): the same list, and the same comparison, as for a username. Checked when a
    token is created; a token that already has such a name keeps working."""
    if name_key(name) in RESERVED_NAMES:
        raise invalid(field, "invalid_value", f"'{name}' is a reserved name; pick another")
    return name


def check_token_name_free(tx, name):
    """The other direction: a service token may not take a username."""
    if tx.users.by_username_key(name_key(name)) is not None:
        raise invalid("name", "invalid_value", f"'{name}' is a user's name; a service token can't take it")


def create_user(tx, username, password_hash, role, now, display_name="", must_change_password=False):
    """The new user's row. `password_hash` comes from hash_password(), computed before the transaction."""
    check_username(username)
    check_role(role)
    check_username_free(tx, username)
    try:
        user_id = tx.users.create(username, password_hash, role, now, display_name=check_display_name(display_name),
                                  must_change_password=must_change_password)
    except UsernameTaken:
        raise AccountError("taken", f"a user named '{username}' exists", "username") from None
    user = tx.users.by_id(user_id)
    record(tx, "account.user_created", "user", user["username"], now,
           {"user": event_user(user), "must_change_password": bool(must_change_password)})
    return user


def find_user(tx, username):
    """The user row (with id, without the hash) or AccountError not_found."""
    row = tx.users.by_username_key(name_key(username)) if isinstance(username, str) and USERNAME.fullmatch(
        username) else None
    if row is None:
        raise AccountError("not_found", f"user '{username}' not found")
    row.pop("password_hash", None)
    return row


def _keep_an_admin(tx, user, what):
    if user["role"] == "admin" and user["disabled_at"] is None and tx.users.admin_count_active() <= 1:
        raise AccountError("conflict", f"'{user['username']}' is the last active admin and can't be {what}; make "
                                       "another admin first")


def set_password(tx, user, password_hash, now, must_change=False, keep_session=None, revoke_tokens=False,
                 own=False):
    """A new password ends every session of the user (ADR-0017 §4), optionally but one. revoke_tokens (TKT-256):
    the user's live tokens are revoked in the same transaction, so a reset after a suspected leak leaves nothing
    of the user's signed in. Returns how many tokens that revoked (0 without revoke_tokens).
    The event (TKT-248): `account.password_changed` when the user changed their own password with the current one
    (`own`), else `account.password_reset`, which also says how many tokens were revoked."""
    try:
        tx.users.set_password(user["id"], password_hash, now, must_change=must_change)
    except UnknownUser:
        raise AccountError("not_found", f"user '{user['username']}' not found") from None
    ended = tx.sessions.delete_for_user(user["id"], except_id=keep_session)
    revoked = revoke_user_tokens(tx, user, now) if revoke_tokens else 0
    data = {"user": event_user(user), "sessions_revoked": ended}
    if own:
        record(tx, "account.password_changed", "user", user["username"], now, data)
    else:
        record(tx, "account.password_reset", "user", user["username"], now,
               dict(data, must_change_password=bool(must_change), tokens_revoked=revoked))
    return revoked


def revoke_user_tokens(tx, user, now):
    """Revoke every token of this user that is not revoked yet (an expired one too: it is dead either way, and the
    list then shows when it was cut). Service tokens and other users' tokens have another owner and are not read.
    The count. No event per token: the caller's event carries the count (`tokens_revoked`)."""
    return sum(1 for t in tx.tokens.list_for_user(user["id"])
               if t["revoked_at"] is None and tx.tokens.revoke(t["id"], now))


def set_disabled(tx, user, disabled, now):
    """Returns the change for `account.user_updated` ({} when nothing changed); the caller hands it to
    record_user_updated()."""
    if disabled and user["disabled_at"] is None:
        _keep_an_admin(tx, user, "disabled")
        tx.users.set_disabled(user["id"], now)
        tx.sessions.delete_for_user(user["id"])  # their tokens stop at the next request (authenticate reads it)
        return {"disabled": {"old": False, "new": True}}
    if not disabled and user["disabled_at"] is not None:
        tx.users.set_disabled(user["id"], None)
        return {"disabled": {"old": True, "new": False}}
    return {}


def set_role(tx, user, role):
    """Returns the change for `account.user_updated` ({} when the role is the same)."""
    check_role(role)
    if role == user["role"]:
        return {}
    if role != "admin":
        _keep_an_admin(tx, user, "demoted")
    tx.users.set_role(user["id"], role)
    return {"role": {"old": user["role"], "new": role}}


# ---------------------------------------------------------------- security events (TKT-248, ADR-0017 §10)
# `account.*` in the change feed (ADR-0009 §9): who changed which account, token or session, for the admin of a
# server on a public URL. Written by the functions of this module in the caller's write transaction (the
# transactional outbox, like every other event), so a change and its event commit or roll back together.
# GET /api/v1/events returns them to the admin scope only (lesto/api/v1.py list_events).
# Never in the data: a password, a hash, a token secret, a session id or a cookie value. A token is named by its
# id, name and scope; sessions by their count.

EVENT_PREFIX = "account."
EVENT_TYPES = ("account.user_created", "account.user_updated", "account.password_reset", "account.password_changed",
               "account.token_created", "account.token_revoked", "account.sessions_revoked", "account.login_burst")
BURST_LIMITS = ("pair", "address", "username")  # which limit tripped; TKT-294's kinds


def is_account_event(event_type):
    return isinstance(event_type, str) and event_type.startswith(EVENT_PREFIX)


def record(tx, event_type, subject_type, subject_key, now, data, actor=True):
    """Append one account event in this write transaction. The actor is the transaction's principal and agent
    (tx.ctx); actor=False for a change nobody signed in made (a login burst)."""
    assert event_type in EVENT_TYPES, event_type
    ctx = tx.ctx
    return tx.events.append(event_type, subject_type, str(subject_key), data, ctx.request_id, now,
                            actor_principal=ctx.principal if actor else None,
                            actor_agent=(ctx.agent or None) if actor else None)


def event_user(user, **changed):
    """data.user: the account an event is about, as it is after the change."""
    row = dict(user, **changed)
    return {"username": row["username"], "role": row["role"], "disabled": row["disabled_at"] is not None}


def event_token(row, owner):
    """data.token: never the secret or its hash. `owner` is the username of a user's token, None for a service
    token."""
    return {"id": row["id"], "name": row["name"], "scope": row["scope"], "user": owner,
            "expires_at": row["expires_at"]}


def record_user_updated(tx, user, changes, now):
    """`account.user_updated` for the role and disabled changes of one request (set_role's and set_disabled's
    results merged); nothing when there is none. `user` is the row after the change."""
    if changes:
        record(tx, "account.user_updated", "user", user["username"], now,
               {"user": event_user(user), "changes": changes})


def record_token_created(tx, row, owner, now):
    record(tx, "account.token_created", "token", row["id"], now, {"token": event_token(row, owner)})


def record_token_revoked(tx, row, owner, now):
    record(tx, "account.token_revoked", "token", row["id"], now, {"token": event_token(row, owner)})


def record_sessions_revoked(tx, user, ended, now):
    """`account.sessions_revoked`: a sign-out everywhere that ended `ended` sessions. Nothing when it ended none,
    so repeating the request can't grow the feed."""
    if ended:
        record(tx, "account.sessions_revoked", "user", user["username"], now,
               {"user": event_user(user), "sessions_revoked": ended})


def username_hint(submitted):
    """How an event (and the log) names a username no account has: its first two characters. People type their
    password into the name field, so the rest is never kept."""
    shown = submitted[:2] if isinstance(submitted, str) and USERNAME.fullmatch(submitted[:2] or "-") else ""
    return f"{shown}..."


class BurstReporter:
    """Writes `account.login_burst`, and keeps a flood of guesses from growing the database: at most one event per
    key per `window` seconds and `per_hour` in an hour overall; the rest is dropped and counted. The write is its
    own small transaction on its own thread, off the login's path: when the database is busy or the write fails,
    the event is dropped with one log line, never retried and never raised into the login.

    write(event) is the server's: one Store.write that calls record_login_burst(tx, event, now)."""

    def __init__(self, write, log, window=900.0, per_hour=20, clock=time.monotonic, threaded=True):
        self.write, self.log, self.window, self.per_hour, self.clock = write, log, window, per_hour, clock
        self.threaded = threaded
        self._reported, self._times, self._lock = {}, [], threading.Lock()
        self.dropped = 0

    def _admit(self, key):
        at = self.clock()
        with self._lock:
            self._times = [t for t in self._times if at - t < 3600]
            self._reported = {k: t for k, t in self._reported.items() if at - t < self.window}
            if key in self._reported or len(self._times) >= self.per_hour:
                self.dropped += 1
                return False
            self._reported[key] = at
            self._times.append(at)
            return True

    def report(self, limit, address, failures, username=None, submitted=None, window_seconds=None):
        """One burst: `limit` is which limit tripped (BURST_LIMITS). `username` is the account's name when the
        attempts aimed at an existing account, else None with `submitted` (what was typed, kept as a two-character
        hint only). Returns True when an event was handed to the writer."""
        if limit not in BURST_LIMITS:
            raise ValueError(f"unknown login limit {limit!r}")
        address = address or None
        if limit == "address":  # whatever the username
            username = None
        hint = None if username or limit == "address" else username_hint(submitted)
        key = (limit, name_key(username) if username else hint, address if limit != "username" else None)
        if not self._admit(key):
            return False
        event = {"limit": limit, "username": username, "username_hint": hint, "address": address,
                 "failures": int(failures),
                 "window_seconds": int(window_seconds if window_seconds is not None else self.window)}
        if self.threaded:
            threading.Thread(target=self._write, args=(event,), name="login-burst-event", daemon=True).start()
        else:
            self._write(event)
        return True

    def _write(self, event):
        try:
            self.write(event)
        except Exception as e:  # noqa: BLE001 -- a busy or unreachable database must not reach the login
            self.log(f"account.login_burst event dropped ({type(e).__name__}); the failed logins are in this log")


def record_login_burst(tx, event, now):
    """The event of BurstReporter.report(), in the reporter's own transaction. Subject: the client address
    (`unknown` when there is none), for every limit: a name nobody has can't be a `user` subject, and one event
    type has one subject type (ADR-0009 §9). The account aimed at is data.username. No actor: nobody was signed
    in."""
    record(tx, "account.login_burst", "address", event["address"] or "unknown", now, event, actor=False)


# ---------------------------------------------------------------- sessions (ADR-0017 §4)

def new_session_id():
    """32 random bytes, URL-safe: the cookie's value. Only its SHA-256 is stored."""
    return secrets.token_urlsafe(32)


def session_hash(session_id):
    return hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()


COOKIE = "lesto_session"
_COOKIE_VALUE = re.compile(r"[A-Za-z0-9_-]{20,200}")


def cookie_name(secure):
    """`__Host-` binds the cookie to this host over HTTPS only (no Domain, Path=/); it needs Secure."""
    return f"__Host-{COOKIE}" if secure else COOKIE


def set_cookie(session_id, secure, max_age):
    return (f"{cookie_name(secure)}={session_id}; Path=/; Max-Age={int(max_age)}; HttpOnly; SameSite=Lax"
            + ("; Secure" if secure else ""))


def clear_cookie(secure):
    return f"{cookie_name(secure)}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" + ("; Secure" if secure else "")


def cookie_value(headers, secure):
    """The session id a request carries, or None. Only the cookie of this server's mode counts: under HTTPS the
    `__Host-` one, so a cookie planted from plain HTTP or a sibling host is ignored."""
    want = cookie_name(secure)
    for header in headers.get_all("Cookie") or []:
        for part in header.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name == want and _COOKIE_VALUE.fullmatch(value):
                return value
    return None


# ---------------------------------------------------------------- the device cookie (ADR-0017 §10, TKT-294)
# A browser that has signed in as a user keeps a mark of it: `v1.<username key>.<issued>.<HMAC>`. Its effect: a
# login for that username from that browser skips the username's slow lane and the block of its client address
# (LoginThrottle; the address since TKT-325), so neither a stranger guessing at a known name nor someone failing
# logins from the same shared address can keep its owner out on a device they already use. The limit per name
# and address still holds for it. It never replaces the password check and is no authentication factor, so it
# needs no revocation.

DEVICE_COOKIE = "lesto_dev"
DEVICE_MAX_AGE = 400 * 86400  # the longest a browser keeps a cookie
DEVICE_KEY_BYTES = 32
DEVICE_KEY_FILE = "device.key"
_DEVICE_VALUE = re.compile(r"v1\.([a-z0-9][a-z0-9._-]{0,59})\.([0-9]{1,12})\.([0-9a-f]{64})")


class DeviceKey:
    """The HMAC key of the device cookies: 32 random bytes in `<data dir>/device.key`, mode 0600, made at the first
    successful login. It is a file, not a row, so it is in no snapshot, mirror copy or export. The file is read at
    every use: deleting it makes every device cookie worthless at once (they count as no cookie), and the next
    login makes a new key."""

    def __init__(self, path):
        self.path, self.problem = Path(path), None

    def read(self):
        """The key, or None: no file yet, or one that is not a key."""
        try:
            with open(self.path, "rb") as f:
                key = f.read(DEVICE_KEY_BYTES + 1)
        except FileNotFoundError:
            self.problem = None
            return None
        except OSError as e:
            self.problem = f"{self.path} can't be read ({e.strerror or e})"
            return None
        if len(key) != DEVICE_KEY_BYTES:
            self.problem = f"{self.path} is not a {DEVICE_KEY_BYTES}-byte key (delete it and a new one is made)"
            return None
        self.problem = None
        return key

    def ensure(self):
        """The key, made now if there is none. None (with `problem` set) if it can't be made or the file there is
        not a key. The file appears whole or not at all: the bytes go to a temporary file beside it (0600, fsync),
        which is then hard-linked to the name. A crash or a power cut at any point leaves no key or a complete
        one, never a short file that would switch device cookies off until someone deleted it. The link fails if
        the name exists, so of two logins that start at once one makes the key and the other reads it. A
        temporary file left behind by a crash is never read and does no harm."""
        key = self.read()
        if key is not None or self.problem:
            return key
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError as e:
            self.problem = f"{self.path} can't be made ({e.strerror or e})"
            return None
        key = secrets.token_bytes(DEVICE_KEY_BYTES)
        try:
            try:
                if os.write(fd, key) != DEVICE_KEY_BYTES:
                    raise OSError("short write")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.link(tmp, self.path)
        except FileExistsError:
            return self.read()  # another login made it a moment ago
        except OSError as e:
            self.problem = f"{self.path} can't be written ({e.strerror or e})"
            return None
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        try:  # the new name on disk too; without it a power cut may lose the key, and the next login makes one
            dirfd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except OSError:
            pass
        self.problem = None
        return key


def device_cookie_name(secure):
    return f"__Host-{DEVICE_COOKIE}" if secure else DEVICE_COOKIE


def device_value(key, name, issued):
    """`v1.<username key>.<issued unix>.<hex HMAC-SHA256(key, "v1.<username key>.<issued>")>`."""
    signed = f"v1.{name}.{int(issued)}"
    return f"{signed}.{hmac.new(key, signed.encode('ascii'), hashlib.sha256).hexdigest()}"


def set_device_cookie(key, username, secure, at=None):
    value = device_value(key, name_key(username), time.time() if at is None else at)
    return (f"{device_cookie_name(secure)}={value}; Path=/; Max-Age={DEVICE_MAX_AGE}; HttpOnly; SameSite=Lax"
            + ("; Secure" if secure else ""))


def device_cookie_values(headers, secure):
    """What a request carries under the device cookie's name (of this server's mode, as for the session cookie)."""
    want, found = device_cookie_name(secure), []
    for header in headers.get_all("Cookie") or []:
        for part in header.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name == want and len(found) < 4:
                found.append(value)
    return found


def device_known(values, key, name, at=None):
    """True if one of the cookie values is this server's mark for the username key `name`: the HMAC is right,
    the name is this one, and it was issued at most DEVICE_MAX_AGE ago (and not in the future)."""
    if not key or not name:
        return False
    at = time.time() if at is None else at
    for value in values:
        m = _DEVICE_VALUE.fullmatch(value)
        if m is None or m.group(1) != name:
            continue
        issued = int(m.group(2))
        if hmac.compare_digest(device_value(key, name, issued), value) and -300 <= at - issued <= DEVICE_MAX_AGE:
            return True
    return False


# ---------------------------------------------------------------- the login throttle (in memory, ADR-0017 §10)

@dataclass
class _Entry:
    failures: int = 0
    last: float = 0.0
    blocked_until: float = 0.0
    times: deque = None  # a slow-lane entry only: when its last failures were


Burst = namedtuple("Burst", "kind name address count")  # kind: "pair", "address" or "username"


class LoginThrottle:
    """Failed logins (and failed checks of a current password), counted under three keys (ADR-0017 §10 as amended
    by TKT-294). Nothing is stored: a restart resets it.

    - pair (username key, client address): after PAIR_LIMIT failures inside `window` seconds that address is
      refused for that name for `base` seconds, doubling with each further failure up to `ceiling`. The only key
      that can stop the right person on a device they have used, and only from the address the failures came
      from. A success clears it. It holds for everyone, `exempt` or not.
    - address (any username, existing or not): the same after ADDRESS_LIMIT failures. An `exempt` caller is not
      refused by it, and an `exempt` caller's failures are not counted under it (TKT-325): people who share an
      address (an office NAT) share this key, and one of them must not be able to shut the others out of
      browsers they already use, nor push the address towards its block by mistyping. Password stuffing from
      the address carries no device cookie for the names it tries, so it is counted and refused as before.
    - username, the slow lane: while more than SLOW_LIMIT failures for one name, from any address, lie inside the
      last SLOW_WINDOW seconds, a further check for that name is refused until SLOW_WAIT seconds after the newest
      of them (TKT-324: not the oldest, which made the wait a minute while Retry-After said 10). Never a doubling
      wait, never a long lock: SLOW_WAIT seconds after the last counted failure nobody waits. A refused try is
      not counted, so while the lane is on one more guess gets a password check every SLOW_WAIT seconds: the
      SLOW_LIMIT + 1 that turn it on and then SLOW_WINDOW / SLOW_WAIT - 1 more, at most 16 guesses at one name
      in any minute. A caller who is `exempt` skips it; an `exempt` caller's failure is still counted in it (it
      is still a guess at the name).

    `exempt` is the caller's to establish before it asks: a valid device cookie for the very name submitted
    (device_known), or a client address in LESTO_LOGIN_ALLOW.

    A key is forgotten `window` (the slow lane: SLOW_WINDOW) seconds after its last failure. failed() returns the
    keys that crossed their limit with this failure, as Bursts for the log or the event writer: at most one per
    key per `window`, and BURSTS_PER_HOUR in all, so a flood of guesses can't flood them."""

    PAIR_LIMIT, ADDRESS_LIMIT = 5, 20  # an address may be a whole team behind one proxy
    SLOW_LIMIT, SLOW_WINDOW, SLOW_WAIT = 10, 60.0, 10.0
    BURSTS_PER_HOUR = 20

    def __init__(self, window=900.0, base=30.0, ceiling=900.0, clock=time.monotonic, max_entries=20000):
        self.window, self.base, self.ceiling, self.clock, self.max_entries = window, base, ceiling, clock, max_entries
        self._entries, self._lock = {}, threading.Lock()
        self._signalled, self._signals = {}, deque()

    @staticmethod
    def _keys(name, address):
        """(pair key, address key, slow-lane key); None for one that can't be formed."""
        return ((("pair", name, address or "") if name else None), (("addr", address) if address else None),
                (("name", name) if name else None))

    def _live(self, key, at):
        e = self._entries.get(key)
        if e is None:
            return None
        if e.times is not None:
            while e.times and at - e.times[0] > self.SLOW_WINDOW:
                e.times.popleft()
            gone = not e.times
        else:
            gone = at - e.last > self.window and at >= e.blocked_until
        if gone:
            del self._entries[key]
            return None
        return e

    def _slow_wait(self, key, at):
        """Seconds until the slow lane lets this name be tried: SLOW_WAIT after its newest counted failure while
        more than SLOW_LIMIT lie inside the window, so never more than SLOW_WAIT and exactly what Retry-After
        says (TKT-324)."""
        e = self._live(key, at)
        if e is None or len(e.times) <= self.SLOW_LIMIT:
            return 0.0
        return max(0.0, e.times[-1] + self.SLOW_WAIT - at)

    def retry_after(self, name, address, exempt=False):
        """Whole seconds until this name may be tried from this address; 0 if nothing stands in the way. An
        `exempt` caller is held by the pair key only."""
        pair, addr, slow = self._keys(name, address)
        at = self.clock()
        with self._lock:
            waits = [e.blocked_until - at for k in ((pair,) if exempt else (pair, addr)) if k
                     for e in [self._live(k, at)] if e and e.blocked_until > at]
            if slow and not exempt:
                waits.append(self._slow_wait(slow, at))
        wait = max(waits, default=0.0)
        return max(1, math.ceil(wait)) if wait > 0 else 0

    def _make_room(self, at):
        if len(self._entries) < self.max_entries:
            return
        for k in list(self._entries):  # forget what has expired
            self._live(k, at)
        if len(self._entries) >= self.max_entries:  # still full: drop the older half, a key that is blocked last
            order = sorted(self._entries.items(), key=lambda kv: (kv[1].blocked_until > at, kv[1].last))
            for k, _ in order[:self.max_entries // 2]:
                del self._entries[k]

    def _signal(self, key, burst, at):
        """`burst` if this key may be reported now, else None."""
        for k in [k for k, t in self._signalled.items() if at - t >= self.window]:
            del self._signalled[k]
        while self._signals and at - self._signals[0] >= 3600.0:
            self._signals.popleft()
        if key in self._signalled or len(self._signals) >= self.BURSTS_PER_HOUR:
            return None
        self._signalled[key] = at
        self._signals.append(at)
        return burst

    def failed(self, name, address, exempt=False):
        """Count one failed password check. Returns the Bursts to report (usually none). An `exempt` caller's
        failure counts for the pair and the slow lane, not for the address."""
        pair, addr, slow = self._keys(name, address)
        if exempt:
            addr = None
        at, crossed = self.clock(), []
        with self._lock:
            self._make_room(at)
            for key, limit, kind in ((pair, self.PAIR_LIMIT, "pair"), (addr, self.ADDRESS_LIMIT, "address")):
                if key is None:
                    continue
                e = self._live(key, at) or self._entries.setdefault(key, _Entry())
                e.failures, e.last = e.failures + 1, at
                over = e.failures - limit
                if over >= 0:
                    e.blocked_until = at + min(self.ceiling, self.base * 2 ** min(over, 16))
                if over == 0:
                    crossed.append((key, Burst(kind, name if kind == "pair" else None, address or "", e.failures)))
            if slow is not None:
                e = self._live(slow, at) or self._entries.setdefault(slow, _Entry(times=deque()))
                e.times.append(at)
                e.last = at
                while len(e.times) > self.SLOW_LIMIT + 1:  # the wait needs only the newest SLOW_LIMIT + 1
                    e.times.popleft()
                if len(e.times) > self.SLOW_LIMIT:
                    crossed.append((slow, Burst("username", name, address or "", len(e.times))))
            return [b for b in (self._signal(key, burst, at) for key, burst in crossed) if b is not None]

    def succeeded(self, name, address):
        """The right password from this address: its count for this name starts again. The address's own count
        and the name's slow lane stay: they count other people's failures too."""
        pair = self._keys(name, address)[0]
        with self._lock:
            self._entries.pop(pair, None)


def throttle_name(username):
    """The username key the throttle counts a submitted name under, whether or not such a user exists."""
    return name_key(username)[:USERNAME_MAX + 4] if isinstance(username, str) and username else None


LOOPBACK_PROXIES = ("127.0.0.0/8", "::1/128")


def parse_networks(value, default=()):
    """Comma-separated addresses or CIDR networks. Returns (networks, the entries that could not be read)."""
    nets, bad = [], []
    for raw in (value.split(",") if value and value.strip() else default):
        raw = raw.strip()
        if not raw:
            continue
        try:
            nets.append(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            bad.append(raw)
    return nets, bad


def parse_proxies(value):
    """LESTO_TRUSTED_PROXIES: comma-separated addresses or CIDR networks (default: loopback)."""
    return parse_networks(value, LOOPBACK_PROXIES)


def address_in(address, nets):
    """True if the client address (as client_address returns it) is in one of the networks (LESTO_LOGIN_ALLOW)."""
    ip = _address(address or "") if nets else None
    return ip is not None and any(ip in net for net in nets)


def _address(text):
    try:
        ip = ipaddress.ip_address(text.strip().strip("[]"))
    except ValueError:
        return None
    return ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip


def client_address(peer, forwarded_for, trusted):
    """The address a login is counted against: the peer, unless the peer is a trusted proxy, in which case the
    rightmost X-Forwarded-For entry that isn't one (what the nearest trusted proxy saw). A header from anyone
    else is ignored, so a client can't pick its own address."""
    ip = _address(peer or "")
    if ip is None:
        return peer or ""
    if not any(ip in net for net in trusted) or not forwarded_for:
        return str(ip)
    for part in reversed(",".join(forwarded_for).split(",")):
        hop = _address(part)
        if hop is None:
            break
        if not any(hop in net for net in trusted):
            return str(hop)
    return str(ip)
