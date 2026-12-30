"""ADR-019 rate limiter arithmetic, with a fake clock."""

from __future__ import annotations

import pytest

from axiom_api.ratelimit import (
    UNATTRIBUTED,
    Limits,
    LockOut,
    RateLimiter,
    TokenBuckets,
    client_key,
    redact,
    retry_after,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_bucket_allows_a_burst_then_refills_at_the_rate() -> None:
    clock = Clock()
    buckets = TokenBuckets(clock)
    assert all(buckets.take("u", 60) is None for _ in range(60))  # burst = one minute
    wait = buckets.take("u", 60)
    assert wait == pytest.approx(1.0)  # one token per second
    clock.now += 1.0
    assert buckets.take("u", 60) is None
    assert buckets.take("other", 60) is None  # keys are independent


def test_bucket_memory_is_bounded() -> None:
    buckets = TokenBuckets(Clock(), max_keys=3)
    for key in "abcd":
        buckets.take(key, 1)
    assert buckets.take("a", 1) is None  # "a" was evicted, so it starts with a full bucket
    assert buckets.take("d", 1) is not None


def test_lockout_after_failures_within_the_window_and_expiry() -> None:
    clock = Clock()
    lock = LockOut(failures=3, minutes=15, clock=clock)
    assert not lock.failed("1.2.3.4") and not lock.failed("1.2.3.4")
    assert lock.blocked("1.2.3.4") is None
    assert lock.failed("1.2.3.4")  # third failure starts the lock-out
    assert lock.blocked("1.2.3.4") == pytest.approx(900)
    assert lock.blocked("5.6.7.8") is None
    clock.now += 901
    assert lock.blocked("1.2.3.4") is None


def test_failures_outside_the_window_do_not_count() -> None:
    clock = Clock()
    lock = LockOut(failures=2, minutes=1, clock=clock)
    lock.failed("k")
    clock.now += 61
    assert not lock.failed("k")


def test_shared_unattributed_key_is_never_locked_out() -> None:
    lock = LockOut(failures=1, minutes=15, clock=Clock())
    assert not lock.failed(UNATTRIBUTED)
    assert lock.blocked(UNATTRIBUTED) is None


def test_lockout_can_be_turned_off() -> None:
    lock = LockOut(failures=0, minutes=15, clock=Clock())
    assert not any(lock.failed("k") for _ in range(100))


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        (" 203.0.113.7 ", "203.0.113.7"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("2001:db8::1", "2001:db8::/64"),
        ("2001:db8::2", "2001:db8::/64"),  # same /64: same budget
        ("not an ip", UNATTRIBUTED),
        ("", UNATTRIBUTED),
        (None, UNATTRIBUTED),
        ("1" * 100, UNATTRIBUTED),
    ],
)
def test_client_key(raw: str | None, key: str) -> None:
    assert client_key(raw) == key


def test_redacted_keys_do_not_reveal_the_address() -> None:
    assert "203.0.113.7" not in redact("203.0.113.7")
    assert redact("203.0.113.7") == redact("203.0.113.7")
    assert redact(UNATTRIBUTED) == UNATTRIBUTED


def test_reads_writes_and_signin_have_separate_budgets() -> None:
    limiter = RateLimiter(Limits(5, 2, 3, 2, 15), Clock())
    assert limiter.check_user("u1", write=True) is None
    assert limiter.check_user("u1", write=True) is None
    assert limiter.check_user("u1", write=True) is not None
    assert limiter.check_user("u1", write=False) is None  # reads unaffected
    assert limiter.check_user("u2", write=True) is None  # other users unaffected
    assert all(limiter.check_signin("9.9.9.9") is None for _ in range(3))
    assert limiter.check_signin("9.9.9.9") == ("rate_limited", pytest.approx(20.0))
    limiter.signin_failed("8.8.8.8")
    assert limiter.signin_failed("8.8.8.8")
    refused = limiter.check_signin("8.8.8.8")
    assert refused is not None and refused[0] == "locked_out"


def test_retry_after_is_a_whole_number_of_seconds() -> None:
    assert retry_after(0.01) == "1" and retry_after(20.2) == "21"
