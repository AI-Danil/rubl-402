import pytest
from helpers import Clock

from rubl402.auth import RateLimiter, address_key


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("10.0.0.1", "10.0.0.1"),
        ("::ffff:10.0.0.1", "10.0.0.1"),
        ("2001:db8:abcd:1::1", "2001:db8:abcd::/48"),
        (
            "2001:db8:abcd:ffff::99",
            "2001:db8:abcd::/48",
        ),  # вся сеть /48 — один источник
        ("fe80::1%eth0", "fe80::/48"),
        (None, "unknown"),
        ("", "unknown"),
        ("   ", "unknown"),
        ("not-an-ip", "unknown"),
        ("10.0.0.1, 10.0.0.2", "unknown"),
    ],
)
def test_address_key(raw, expected):
    assert address_key(raw) == expected


def test_rate_limiter_window():
    clock = Clock()
    limiter = RateLimiter(limit=2, clock=clock)
    assert limiter.allow("a") and limiter.allow("a")
    assert limiter.allow("a") is False
    assert limiter.allow("b") is True  # ключи независимы
    clock.advance(59)
    assert limiter.allow("a") is False
    clock.advance(2)
    assert limiter.allow("a") is True


def test_full_does_not_create_records():
    clock = Clock()
    limiter = RateLimiter(limit=1, clock=clock)
    for _ in range(5):
        assert limiter.full("a") is False  # проверка записей не создаёт
    assert limiter.allow("a") is True
    assert limiter.full("a") is True
    assert limiter.allow("a") is False


def test_refund_returns_one_slot():
    limiter = RateLimiter(limit=1, clock=Clock())
    assert limiter.allow("a") is True
    limiter.refund("a")
    limiter.refund("never-seen")  # без записей — ничего
    assert limiter.allow("a") is True
    assert limiter.allow("a") is False


def test_old_keys_are_swept():
    clock = Clock()
    limiter = RateLimiter(limit=1, max_keys=10, clock=clock)
    for i in range(10):
        limiter.allow(f"k{i}")
    clock.advance(61)
    limiter.allow("fresh")
    assert len(limiter) <= 2


def test_key_count_is_capped_even_if_nothing_expires():
    limiter = RateLimiter(limit=1, max_keys=5, clock=Clock())
    for i in range(50):
        limiter.allow(f"k{i}")
    assert len(limiter) <= 5
