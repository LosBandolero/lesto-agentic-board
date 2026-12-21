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
- the session cookie.

Nothing here logs, prints or returns a password, a hash or a session id. The routes are in lesto/api/v1.py, the
`lesto user ... --local` command in server.py; both reach the database only through `tx` (the Store's repositories).
"""
import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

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
_slot_wait = 15.0


class HashBusy(RuntimeError):
    """Too many password hashes are being computed; the caller answers 503 and the client retries."""


def configure(concurrency=None, wait=None):
    """How many hashes may run at once (each scrypt takes ~128 MB) and how long a request waits for a slot."""
    global _slots, _slot_wait
    if concurrency is not None:
        _slots = threading.BoundedSemaphore(max(1, int(concurrency)))
    if wait is not None:
        _slot_wait = float(wait)


def _seam(name):
    """Test seams, honoured only with LESTO_TEST_SEAMS=1 (like the storage layer's); never set in production."""
    return os.environ.get("LESTO_TEST_SEAMS") == "1" and os.environ.get(name) == "1"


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
    if not _slots.acquire(timeout=_slot_wait):
        raise HashBusy("too many logins at once; try again")
    try:
        if algorithm == "scrypt":
            n, r, p = params
            return hashlib.scrypt(data, salt=salt, n=n, r=r, p=p, dklen=KEY_BYTES, maxmem=128 * n * r * 2 + 2 ** 20)
        return hashlib.pbkdf2_hmac("sha256", data, salt, params[0], dklen=KEY_BYTES)
    finally:
        _slots.release()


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
    return tx.users.by_id(user_id)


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


def set_password(tx, user, password_hash, now, must_change=False, keep_session=None):
    """A new password ends every session of the user (ADR-0017 §4), optionally but one."""
    try:
        tx.users.set_password(user["id"], password_hash, now, must_change=must_change)
    except UnknownUser:
        raise AccountError("not_found", f"user '{user['username']}' not found") from None
    tx.sessions.delete_for_user(user["id"], except_id=keep_session)


def set_disabled(tx, user, disabled, now):
    if disabled and user["disabled_at"] is None:
        _keep_an_admin(tx, user, "disabled")
        tx.users.set_disabled(user["id"], now)
        tx.sessions.delete_for_user(user["id"])  # their tokens stop at the next request (authenticate reads it)
    elif not disabled and user["disabled_at"] is not None:
        tx.users.set_disabled(user["id"], None)


def set_role(tx, user, role):
    check_role(role)
    if role != user["role"]:
        if role != "admin":
            _keep_an_admin(tx, user, "demoted")
        tx.users.set_role(user["id"], role)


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


# ---------------------------------------------------------------- the login throttle (in memory, ADR-0017 §10)

@dataclass
class _Entry:
    failures: int = 0
    last: float = 0.0
    blocked_until: float = 0.0


class LoginThrottle:
    """Failed logins per username and per client address. After `limit` failures in a row inside `window`
    seconds the key is refused for `base` seconds, doubling with each further failure up to `ceiling`. A key is
    forgotten `window` seconds after its last failure; a success clears the username. Nothing is stored: a
    restart resets it."""

    LIMITS = {"user": 5, "addr": 20}  # an address may be a whole team behind one proxy

    def __init__(self, window=900.0, base=30.0, ceiling=900.0, clock=time.monotonic, max_entries=20000):
        self.window, self.base, self.ceiling, self.clock, self.max_entries = window, base, ceiling, clock, max_entries
        self._entries, self._lock = {}, threading.Lock()

    def _live(self, key, at):
        e = self._entries.get(key)
        if e is not None and at - e.last > self.window and at >= e.blocked_until:
            del self._entries[key]
            return None
        return e

    def retry_after(self, keys):
        """Whole seconds until every key may try again; 0 if none is blocked."""
        at = self.clock()
        with self._lock:
            waits = [e.blocked_until - at for k in keys for e in [self._live(k, at)] if e and e.blocked_until > at]
        return int(max(waits)) + 1 if waits else 0

    def failed(self, keys):
        at = self.clock()
        with self._lock:
            if len(self._entries) >= self.max_entries:
                for k in list(self._entries):  # forget what has expired
                    self._live(k, at)
                if len(self._entries) >= self.max_entries:  # still full: drop the oldest half
                    for k, _ in sorted(self._entries.items(), key=lambda kv: kv[1].last)[:self.max_entries // 2]:
                        del self._entries[k]
            for key in keys:
                e = self._live(key, at) or self._entries.setdefault(key, _Entry())
                e.failures, e.last = e.failures + 1, at
                over = e.failures - self.LIMITS.get(key[0], 5)
                if over >= 0:
                    e.blocked_until = at + min(self.ceiling, self.base * 2 ** min(over, 16))

    def succeeded(self, key):
        with self._lock:
            self._entries.pop(key, None)


def throttle_keys(username, address):
    keys = [("user", name_key(username)[:USERNAME_MAX + 4])] if isinstance(username, str) and username else []
    if address:
        keys.append(("addr", address))
    return keys


LOOPBACK_PROXIES = ("127.0.0.0/8", "::1/128")


def parse_proxies(value):
    """LESTO_TRUSTED_PROXIES: comma-separated addresses or CIDR networks (default: loopback). Returns
    (networks, the entries that could not be read)."""
    nets, bad = [], []
    for raw in (value.split(",") if value and value.strip() else LOOPBACK_PROXIES):
        raw = raw.strip()
        if not raw:
            continue
        try:
            nets.append(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            bad.append(raw)
    return nets, bad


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
