"""Страж: проверка создания платежа до обращения к ЮKassa."""

from rubl402.ledger import Ledger
from rubl402.money import rub_text
from rubl402.prices import PriceList

MAX_DESCRIPTION = 128


class GuardError(Exception):
    """Текст исключения — окончательный отказ, его видят покупатель и модель."""


def check_create_payment(
    prices: PriceList, ledger: Ledger, account_id: int, amount: int, description: str
) -> None:
    if type(amount) is not int:
        raise GuardError("сумма должна быть целым числом копеек")
    if amount not in {p.amount for p in prices.packages}:
        allowed = ", ".join(
            rub_text(p.amount) for p in prices.packages if p.amount <= prices.max_topup
        )
        raise GuardError(f"сумма не из пакетов; допустимо: {allowed}")
    if amount > prices.max_topup:
        raise GuardError(
            f"сумма больше допустимого за одно пополнение ({rub_text(prices.max_topup)})"
        )
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
        raise GuardError(f"описание длиннее {MAX_DESCRIPTION} символов")
    open_payment = ledger.open_payment(account_id)
    if open_payment is not None:
        if open_payment.status == "creating":
            raise GuardError("платёж уже создаётся, повторите через минуту")
        raise GuardError("платёж ждёт оплаты")
    if ledger.topups_last_24h(account_id) + amount > prices.daily_topup_limit:
        raise GuardError(
            f"превышен предел пополнений за сутки ({rub_text(prices.daily_topup_limit)})"
        )
