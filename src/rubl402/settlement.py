"""Зачисление по ответу ЮKassa: единственное место, где ответ становится деньгами.

Её зовут Кассир (alarm=True: находка сразу уходит владельцу в очередь) и
Ревизор (alarm=False: находка остаётся событием для отчёта сверки). Второй
копии этой цепочки быть не должно.
"""

from dataclasses import dataclass

from rubl402.ledger import Ledger, Payment
from rubl402.money import rub_text
from rubl402.yookassa import (
    PaymentInfo,
    YooKassa,
)


@dataclass
class Settled:
    status: str  # 'credited' | 'already' | 'invalid'
    amount: int = 0  # зачисленная сумма, только для 'credited'


def _finding(
    ledger: Ledger,
    kind: str,
    key: str,
    text: str,
    account_id: int | None,
    *,
    alarm: bool,
) -> None:
    """Событие один раз на находку; владельцу — один раз и только при alarm.

    Повторная сверка того же платежа не шумит, а находка Ревизора (alarm=False)
    не съедает уведомление, которое потом положено Кассиру.
    """
    if ledger.note_once(kind, key):
        ledger.add_event(kind, text, account_id)
    if alarm and ledger.note_once(f"{kind}_notice", key):
        ledger.enqueue_notice(text)


def _paid_id(row: Payment) -> str | None:
    """Идентификатор платежа, по которому деньги пришли: у счёта — платёж из него."""
    return row.paid_payment_id if row.kind == "invoice" else row.payment_id


def settle_payment(
    ledger: Ledger, info: PaymentInfo, row: Payment, *, alarm: bool
) -> Settled:
    """'already' значит «деньги уже на балансе»: вызывающий отвечает как на 'credited'."""
    fresh = ledger.payment_by_row(row.row_id)
    if fresh is None:
        raise ValueError("строки платежа нет в Журнале")
    expected = _paid_id(fresh)
    if expected is None:
        raise ValueError("у строки нет идентификатора платежа")
    if info.status != "succeeded":
        raise ValueError("зачисляется только платёж в статусе succeeded")
    if fresh.credited:
        if info.id == expected:
            # зачислен до того, как шлюз научился читать признак, или процесс
            # умер сразу после зачисления: повторная сверка узнаёт его здесь
            _note_test(ledger, info, expected, fresh.account_id)
        return Settled("already")
    if info.id != expected:
        _finding(
            ledger,
            "payment_id_mismatch",
            f"{expected}:{info.id}",
            f"ЮKassa ответила платежом {info.id} вместо {expected}: не зачислен, "
            "решает владелец.",
            fresh.account_id,
            alarm=alarm,
        )
        return Settled("invalid")
    paid = info.amount
    if paid <= 0 or paid > fresh.amount:
        _finding(
            ledger,
            "amount_invalid",
            f"{expected}:{paid}",
            f"Платёж {expected} оплачен на {rub_text(paid)} при запрошенных "
            f"{rub_text(fresh.amount)}: не зачислен, решает владелец; вернуть "
            "платёж — в кабинете ЮKassa.",
            fresh.account_id,
            alarm=alarm,
        )
        return Settled("invalid")
    if paid < fresh.amount:
        # сумма ЮKassa побеждает только вниз; находка пишется до правки суммы,
        # чтобы сбой между шагами её не потерял
        _finding(
            ledger,
            "amount_mismatch",
            f"{expected}:{paid}",
            f"Платёж {expected}: оплачено {rub_text(paid)} из запрошенных "
            f"{rub_text(fresh.amount)}; зачислено оплаченное.",
            fresh.account_id,
            alarm=False,
        )
        ledger.reduce_payment_amount(fresh.row_id, paid)
    # Признак пишется до зачисления: остановка между двумя шагами иначе оставила
    # бы тестовые деньги на счёте без признака, и квитанции звали бы их боевыми.
    # Обратная ошибка — признак без зачисления — только делает пометку строже.
    _note_test(ledger, info, expected, fresh.account_id)
    try:
        credited = ledger.credit_payment(expected, paid)
    except ValueError:
        credited = False  # сумма строки изменилась под нами: решает владелец
    if credited:
        return Settled("credited", paid)
    after = ledger.payment_by_row(fresh.row_id)
    if after is not None and after.credited:
        return Settled("already")
    _finding(
        ledger,
        "paid_but_closed",
        expected,
        f"Платёж {expected} оплачен, но строка закрыта и не зачислена: решает "
        "владелец; вернуть платёж — в кабинете ЮKassa.",
        fresh.account_id,
        alarm=alarm,
    )
    return Settled("invalid")


async def check_row(ledger: Ledger, yk: YooKassa, row: Payment, *, alarm: bool) -> str:
    """Проверка строки по ЮKassa для Кассира и Ревизора.

    'credited' | 'already' | 'waiting' | 'canceled' | 'invalid'. Сбой ЮKassa
    пробрасывается; отметка времени проверки ставится и при сбое (счётчик сбоев).
    """
    fresh = ledger.payment_by_row(row.row_id)
    if fresh is None:
        raise ValueError("строки платежа нет в Журнале")
    if fresh.credited:
        return "already"
    if fresh.status == "canceled":
        return "canceled"
    if fresh.payment_id is None:
        return "waiting"  # создание ещё не подтверждено: спрашивать не о чем
    try:
        outcome = await _check(ledger, yk, fresh, alarm=alarm)
    except Exception:
        ledger.touch_payment_check(fresh.row_id, False)
        raise
    ledger.touch_payment_check(fresh.row_id, True)
    return outcome


async def _check(ledger: Ledger, yk: YooKassa, row: Payment, *, alarm: bool) -> str:
    if row.kind == "invoice":
        invoice = await yk.get_invoice(row.payment_id)
        if invoice.id != row.payment_id:
            return _conflict(ledger, row, invoice.id, alarm=alarm)
        pay_id = row.paid_payment_id or invoice.payment_id
        if pay_id is None:
            if invoice.status == "canceled":
                ledger.mark_payment(row.payment_id, "canceled")
                return "canceled"
            return "waiting"
        if invoice.payment_id not in (None, pay_id):
            return _conflict(ledger, row, invoice.payment_id, alarm=alarm)
    else:
        pay_id = row.payment_id
    info = await yk.get_payment(pay_id)
    if info.id != pay_id:
        _finding(
            ledger,
            "payment_id_mismatch",
            f"{pay_id}:{info.id}",
            f"Ответ ЮKassa относится к другому платежу. Платёж {pay_id} не зачислен, решает владелец.",
            row.account_id,
            alarm=alarm,
        )
        return "invalid"
    if info.status == "canceled":
        if row.kind == "invoice":
            return "waiting"  # неудачная попытка оплаты: счёт можно оплатить заново
        ledger.mark_payment(row.payment_id, "canceled")
        return "canceled"
    if info.status != "succeeded":
        return "waiting"
    if row.kind == "invoice" and row.paid_payment_id is None:
        if not ledger.link_invoice_payment(row.row_id, pay_id):
            row = ledger.payment_by_row(row.row_id) or row
            if row.paid_payment_id != pay_id:
                return _conflict(ledger, row, pay_id, alarm=alarm)
        row = ledger.payment_by_row(row.row_id) or row
    return settle_payment(ledger, info, row, alarm=alarm).status


def _conflict(ledger: Ledger, row: Payment, payment_id: str, *, alarm: bool) -> str:
    _finding(
        ledger,
        "invoice_payment_conflict",
        f"{row.payment_id}:{payment_id}",
        f"Счёт {row.payment_id} назвал платёж {payment_id}, который уже привязан "
        "к другой строке Журнала: не зачислен, решает владелец.",
        row.account_id,
        alarm=alarm,
    )
    return "invalid"


def _note_test(
    ledger: Ledger, info: PaymentInfo, payment_id: str, account_id: int
) -> None:
    """Тестовые деньги зачисляются как любые другие: магазин тестовый целиком.
    Но квитанции после этого не вправе называть списания боевыми."""
    if info.test is True and ledger.note_once("test_payment", "seen"):
        ledger.add_event(
            "test_payment_credited",
            f"Платёж {payment_id} пришёл из тестового магазина ЮKassa: квитанции "
            "этого шлюза дальше помечаются как тестовые.",
            account_id,
        )
