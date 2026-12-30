"""Request rate limits and sign-in lock-out (ADR-019).

* Signed-in users: a token bucket per user for reads (GET) and one for writes (POST:
  changes, uploads, SQL, job starts, copilot turns).
* Sign-in (``/auth/login``, ``/auth/callback``): a token bucket per client address, and a
  lock-out of that address after repeated failed sign-ins.

The client address comes from the web server (BFF), which derives it from
``X-Forwarded-For`` using the number of trusted proxies in front of it
(``AXIOM_TRUSTED_PROXY_HOPS``) and sends it as ``X-Axiom-Client-IP``. The API accepts that
header only on requests carrying the service token, so browsers cannot set it. Requests
without a usable address share one sign-in bucket ("unattributed"); the lock-out is never
applied to that shared key, so one attacker cannot lock everybody out.

State is kept in this process: with several API processes, each enforces its own limits
(the effective limit is the per-process limit times the number of processes). The reverse
proxy's limits remain the first line (docs/deployment/server-review.md). Accounts are locked
by the identity provider; Axiom never sees passwords.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass

from axiom_api.observability import Counter

CLIENT_HEADER = "x-axiom-client-ip"
UNATTRIBUTED = "unattributed"
MAX_KEYS = 50_000  # bounds memory when many addresses (or spoofed ones) appear

RATE_LIMITED = Counter(
    "axiom_rate_limited_total", "Requests refused with 429, by bucket (this process)."
)
SIGNIN_LOCKOUTS = Counter(
    "axiom_signin_lockouts_total", "Client addresses locked out after failed sign-ins."
)


def client_key(raw: str | None) -> str:
    """The client address from the BFF header, normalised; UNATTRIBUTED if absent/invalid."""
    if not raw or len(raw) > 64:
        return UNATTRIBUTED
    try:
        addr = ipaddress.ip_address(raw.strip())
    except ValueError:
        return UNATTRIBUTED
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        # One budget per /64: an IPv6 host can usually pick any address in its /64.
        return str(ipaddress.IPv6Network(f"{addr}/64", strict=False))
    return str(addr)


def redact(key: str) -> str:
    """Log-safe form of a client key (addresses are personal data)."""
    if key == UNATTRIBUTED:
        return key
    return "addr-" + hashlib.sha256(key.encode()).hexdigest()[:12]


@dataclass
class _Bucket:
    tokens: float
    updated: float


class TokenBuckets:
    """Token buckets: ``per_minute`` requests per minute with a burst of the same size."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, max_keys: int = MAX_KEYS):
        self._clock = clock
        self._max = max_keys
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._lock = threading.Lock()

    def take(self, key: str, per_minute: int) -> float | None:
        """Take one token. None if allowed, else seconds until one is available."""
        now = self._clock()
        rate = per_minute / 60.0
        with self._lock:
            b = self._buckets.pop(key, None)
            if b is None:
                b = _Bucket(float(per_minute), now)
            b.tokens = min(float(per_minute), b.tokens + (now - b.updated) * rate)
            b.updated = now
            self._buckets[key] = b  # most recently used last
            while len(self._buckets) > self._max:
                self._buckets.popitem(last=False)
            if b.tokens >= 1.0:
                b.tokens -= 1.0
                return None
            return (1.0 - b.tokens) / rate


class LockOut:
    """Lock a key out for ``minutes`` after ``failures`` failures within ``minutes``."""

    def __init__(
        self,
        failures: int,
        minutes: int,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_KEYS,
    ) -> None:
        self.failures, self.window = failures, minutes * 60.0
        self._clock = clock
        self._max = max_keys
        self._seen: OrderedDict[str, deque[float]] = OrderedDict()
        self._until: dict[str, float] = {}
        self._lock = threading.Lock()

    def blocked(self, key: str) -> float | None:
        """Seconds the key stays locked out, or None."""
        now = self._clock()
        with self._lock:
            until = self._until.get(key)
            if until is None:
                return None
            if until <= now:
                del self._until[key]
                return None
            return until - now

    def failed(self, key: str) -> bool:
        """Record a failure; True if this failure started a lock-out."""
        if key == UNATTRIBUTED or self.failures <= 0:
            return False
        now = self._clock()
        with self._lock:
            times = self._seen.pop(key, None) or deque()
            times.append(now)
            while times and times[0] <= now - self.window:
                times.popleft()
            self._seen[key] = times
            while len(self._seen) > self._max:
                self._seen.popitem(last=False)
            if len(times) >= self.failures and key not in self._until:
                self._until[key] = now + self.window
                times.clear()
                if len(self._until) > self._max:  # drop the soonest to expire
                    del self._until[min(self._until, key=self._until.__getitem__)]
                return True
            return False


@dataclass(frozen=True)
class Limits:
    reads_per_minute: int
    writes_per_minute: int
    signin_per_minute: int
    lockout_failures: int
    lockout_minutes: int


class RateLimiter:
    def __init__(self, limits: Limits, clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self.users = TokenBuckets(clock)
        self.signin = TokenBuckets(clock)
        self.lockout = LockOut(limits.lockout_failures, limits.lockout_minutes, clock)

    def check_user(self, user_id: str, write: bool) -> float | None:
        per_minute = self.limits.writes_per_minute if write else self.limits.reads_per_minute
        wait = self.users.take(f"{'w' if write else 'r'}:{user_id}", per_minute)
        if wait is not None:
            RATE_LIMITED.inc(bucket="writes" if write else "reads")
        return wait

    def check_signin(self, key: str) -> tuple[str, float] | None:
        """(reason, retry_after) if this sign-in request must be refused."""
        locked = self.lockout.blocked(key)
        if locked is not None:
            RATE_LIMITED.inc(bucket="signin_lockout")
            return "locked_out", locked
        wait = self.signin.take(key, self.limits.signin_per_minute)
        if wait is not None:
            RATE_LIMITED.inc(bucket="signin")
            return "rate_limited", wait
        return None

    def signin_failed(self, key: str) -> bool:
        started = self.lockout.failed(key)
        if started:
            SIGNIN_LOCKOUTS.inc()
        return started


def retry_after(seconds: float) -> str:
    return str(max(1, math.ceil(seconds)))
