from dataclasses import replace

import pytest
from helpers import register_payment

from rubl402.guard import MAX_DESCRIPTION, GuardError, check_create_payment
from rubl402.prices import Package


def test_package_amount_passes(ledger, acc, prices):
    check_create_payment(prices, ledger, acc, 30000, "Пополнение")


def test_amount_not_from_packages(ledger, acc, prices):
    with pytest.raises(
        GuardError, match="сумма не из пакетов; допустимо: 100 ₽, 300 ₽, 1000 ₽"
    ):
        check_create_payment(prices, ledger, acc, 12345, "d")


@pytest.mark.parametrize("amount", [30000.0, "30000", True, None])
def test_amount_must_be_int(ledger, acc, prices, amount):
    with pytest.raises(GuardError, match="сумма должна быть целым числом копеек"):
        check_create_payment(prices, ledger, acc, amount, "d")


def test_amount_above_max_topup(ledger, acc, prices):
    wide = replace(
        prices, packages=[*prices.packages, Package("big", "9000 ₽", 900000)]
    )
    with pytest.raises(
        GuardError, match=r"сумма больше допустимого за одно пополнение \(5000 ₽\)"
    ):
        check_create_payment(wide, ledger, acc, 900000, "d")
    with pytest.raises(GuardError, match="допустимо: 100 ₽, 300 ₽, 1000 ₽$"):
        check_create_payment(wide, ledger, acc, 5, "d")


def test_description_length(ledger, acc, prices):
    check_create_payment(prices, ledger, acc, 10000, "я" * MAX_DESCRIPTION)
    with pytest.raises(GuardError, match="описание длиннее 128 символов"):
        check_create_payment(prices, ledger, acc, 10000, "я" * (MAX_DESCRIPTION + 1))
    with pytest.raises(GuardError, match="описание длиннее 128 символов"):
        check_create_payment(prices, ledger, acc, 10000, None)


def test_pending_payment_blocks(ledger, acc, prices):
    register_payment(ledger, acc, "p1", 10000, "u")
    with pytest.raises(GuardError, match="платёж ждёт оплаты"):
        check_create_payment(prices, ledger, acc, 10000, "d")


def test_creating_payment_blocks(ledger, acc, prices):
    ledger.reserve_payment(acc, 10000)
    with pytest.raises(
        GuardError, match="платёж уже создаётся, повторите через минуту"
    ):
        check_create_payment(prices, ledger, acc, 10000, "d")


def paid(ledger, acc, pid, amount):
    register_payment(ledger, acc, pid, amount, "u")
    assert ledger.credit_payment(pid, amount) is True


def test_daily_limit(ledger, acc, prices):
    small = replace(prices, daily_topup_limit=100000)
    paid(ledger, acc, "p1", 30000)
    paid(ledger, acc, "p2", 30000)
    paid(ledger, acc, "p3", 30000)
    with pytest.raises(
        GuardError, match=r"превышен предел пополнений за сутки \(1000 ₽\)"
    ):
        check_create_payment(small, ledger, acc, 30000, "d")


def test_daily_limit_exactly_reached_passes(ledger, acc, prices):
    limit = replace(prices, daily_topup_limit=100000)
    paid(ledger, acc, "p1", 30000)
    paid(ledger, acc, "p2", 30000)
    check_create_payment(limit, ledger, acc, 30000, "d")  # 90000 из 100000 — проходит
    paid(ledger, acc, "p3", 30000)
    exact = replace(prices, daily_topup_limit=120000)
    check_create_payment(exact, ledger, acc, 30000, "d")  # ровно 120000


def test_daily_limit_counts_failed_payment_with_id(ledger, acc, prices):
    small = replace(prices, daily_topup_limit=100000)
    register_payment(ledger, acc, "p1", 100000, "u")
    ledger.fail_payment(ledger.payment("p1").row_id)
    with pytest.raises(GuardError, match="превышен предел"):
        check_create_payment(small, ledger, acc, 10000, "d")


def test_guard_does_not_write(ledger, acc, prices):
    check_create_payment(prices, ledger, acc, 10000, "d")
    assert ledger.open_payment(acc) is None and ledger.topups_last_24h(acc) == 0
