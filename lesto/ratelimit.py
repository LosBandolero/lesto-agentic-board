"""API rate limits (TKT-111; ADR-0009 §10 as amended 2026-12-28). Standard library only.

Token buckets in memory: one lock, no database access, nothing written, nothing at startup. A restart resets them.

- Keys: ("p", principal, "read" | "write") for a token or a session user (a service token's name, a user's
  username: all of one user's tokens and sessions share the two buckets), ("a", client address) for the flood
  guard. The `local` principal of token-free mode never gets a bucket: the caller (the request pipeline) does not
  ask for one.
- A bucket holds at most `burst` requests and refills at `per_minute / 60` a second. A request takes one; a
  refused request takes nothing.
- Bounded: at most `max_buckets` keys. When full, buckets that have refilled completely go first (forgetting one
  changes nothing: a new bucket starts full), then the least recently used half. Forgetting a bucket can only
  favour its client.

The request pipelines (lesto/api/v1.py for /api/v1, server.py for the legacy /api) call check() twice: for the
address before authentication, so a flood of bad tokens costs a dictionary lookup and no database read, and for
the principal after it.
"""
import ipaddress
import math
import threading
import time
from dataclasses import dataclass

DEFAULTS = {"read": 1200, "write": 300, "addr": 6000}  # requests a minute; 0 = unlimited
SETTINGS = {"read": "RATE_READ", "write": "RATE_WRITE", "addr": "RATE_ADDR"}
MAX_PER_MINUTE = 10_000_000
OFF_WORDS, ON_WORDS = ("off", "0", "false", "no"), ("on", "1", "true", "yes", "")
WHAT = {"read": "read requests", "write": "write requests", "addr": "requests from this address"}


def burst_of(per_minute):
    """One tenth of the minute rate, at least 10."""
    return max(10, per_minute // 10)


def request_class(method):
    return "read" if method in ("GET", "HEAD") else "write"


@dataclass(frozen=True)
class Verdict:
    """One bucket's answer for one request. `retry_after` is 0 when the request may go on."""
    kind: str  # read | write | addr
    limit: int  # requests a minute
    remaining: int  # whole requests the bucket holds now
    reset: int  # seconds until the bucket is full again
    retry_after: int = 0

    @property
    def allowed(self):
        return self.retry_after == 0

    def headers(self):
        """The name-neutral quota headers (ADR-0009 §10), whole numbers; Retry-After on a refusal."""
        found = {"RateLimit-Limit": str(self.limit), "RateLimit-Remaining": str(self.remaining),
                 "RateLimit-Reset": str(self.reset)}
        if not self.allowed:
            found["Retry-After"] = str(self.retry_after)
        return found

    def message(self):
        return (f"rate limit reached for {WHAT[self.kind]} ({self.limit} a minute); "
                f"try again in {self.retry_after} s")


def parse_settings(get):
    """(enabled, {"read", "write", "addr": requests a minute}, problems) from LESTO_RATE_LIMIT, LESTO_RATE_READ,
    LESTO_RATE_WRITE and LESTO_RATE_ADDR. `get(name)` returns the setting without its prefix, or None. A value that
    can't be read keeps the default and is reported: a typo must not switch a limit off."""
    problems = []
    raw = get("RATE_LIMIT")
    word = (raw or "").strip().lower()
    if word not in OFF_WORDS + ON_WORDS:
        problems.append(f"LESTO_RATE_LIMIT={raw!r} is neither on nor off; the rate limits stay on")
    rates = {}
    for kind, name in SETTINGS.items():
        raw = get(name)
        text = (raw or "").strip()
        if not text:
            rates[kind] = DEFAULTS[kind]
        elif text.isascii() and text.isdigit() and int(text) <= MAX_PER_MINUTE:
            rates[kind] = int(text)
        else:
            rates[kind] = DEFAULTS[kind]
            problems.append(f"LESTO_{name}={raw!r} is not a whole number of requests a minute (0 to "
                            f"{MAX_PER_MINUTE}, 0 = unlimited); the default {DEFAULTS[kind]} is used")
    return word not in OFF_WORDS, rates, problems


class RateLimiter:
    def __init__(self, rates=None, enabled=True, clock=time.monotonic, max_buckets=20000):
        self.rates = dict(DEFAULTS, **(rates or {}))
        self.enabled, self.clock, self.max_buckets = enabled, clock, max_buckets
        self._buckets, self._lock = {}, threading.Lock()  # key -> [tokens, when they were counted]

    def limits(self, kind):
        """True if requests of this kind (read, write, addr) are limited at all."""
        return self.enabled and self.rates[kind] > 0

    def check(self, key, kind):
        """Take one request from `key`'s bucket of this kind. None when the kind is not limited, else a Verdict."""
        if not self.limits(kind):
            return None
        per_minute = self.rates[kind]
        burst, rate = burst_of(per_minute), per_minute / 60.0
        at = self.clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self.max_buckets:
                    self._evict(at)
                bucket = self._buckets[key] = [float(burst), at]
            else:
                bucket[0] = min(float(burst), bucket[0] + max(0.0, at - bucket[1]) * rate)
                bucket[1] = at
            wait = 0
            if bucket[0] >= 1.0:
                bucket[0] -= 1.0
            else:
                wait = max(1, math.ceil((1.0 - bucket[0]) / rate))
            tokens = bucket[0]
        return Verdict(kind, per_minute, int(tokens), math.ceil((burst - tokens) / rate), wait)

    def _full(self, key, bucket, at):
        per_minute = self.rates[key[2] if key[0] == "p" else "addr"]
        return per_minute <= 0 or bucket[0] + (at - bucket[1]) * per_minute / 60.0 >= burst_of(per_minute)

    def _evict(self, at):
        for key in [k for k, b in self._buckets.items() if self._full(k, b, at)]:
            del self._buckets[key]
        if len(self._buckets) >= self.max_buckets:  # still full: drop the least recently used half
            oldest = sorted(self._buckets.items(), key=lambda kv: kv[1][1])[:max(1, self.max_buckets // 2)]
            for key, _ in oldest:
                del self._buckets[key]

    def __len__(self):
        with self._lock:
            return len(self._buckets)


def is_loopback(address):
    """True for a client address on this machine (127.0.0.0/8, ::1). Never resolves a name."""
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def principal_key(principal, kind):
    return ("p", principal, kind)


def address_key(address):
    return ("a", address)
