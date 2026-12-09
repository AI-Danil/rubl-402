from datetime import UTC, datetime, timedelta

import pytest
from helpers import register_payment

from rubl402.settlement import Settled, check_row, settle_payment
from rubl402.yookassa import PaymentInfo, YooKassaUnavailable

CART = [{"description": "300 ₽", "price": 30000, "quantity": 1}]


async def make_payment_row(ledger, yk, acc, amount=30000):
    info = await yk.create_payment(amount)
    row_id = ledger.reserve_payment(acc, amount)
    assert ledger.attach_payment(row_id, info.id, info.confirmation_url) is True
    return info, ledger.payment_by_row(row_id)


async def make_invoice_row(ledger, yk, acc, amount=30000):
    inv = await yk.create_invoice(
        amount, "d", CART, datetime.now(UTC) + timedelta(days=7)
    )
    row_id = ledger.reserve_payment(acc, amount, kind="invoice")
    assert ledger.attach_payment(row_id, inv.id, inv.url) is True
    return inv, ledger.payment_by_row(row_id)


def kinds(ledger):
    return [e["kind"] for e in ledger.events()]


# --- settle_payment: единственное место зачисления ---


async def test_settle_credits_once_and_repeat_is_already(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    yk.pay(info.id)
    paid = await yk.get_payment(info.id)
    assert settle_payment(ledger, paid, row, alarm=True) == Settled("credited", 30000)
    assert settle_payment(ledger, paid, row, alarm=True) == Settled("already", 0)
    assert ledger.balance(acc) == 30000  # второго зачисления нет


async def test_settle_wrong_payment_id_is_invalid(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    yk.pay(info.id)
    foreign = PaymentInfo("чужой-платёж", "succeeded", 30000, None, "")
    assert settle_payment(ledger, foreign, row, alarm=False).status == "invalid"
    assert ledger.balance(acc) == 0


@pytest.mark.parametrize("paid", [0, -100, 30001, 5_000_000_00])
async def test_settle_bad_amount_is_invalid_with_finding(ledger, yk, acc, paid):
    info, row = await make_payment_row(ledger, yk, acc)
    bad = PaymentInfo(info.id, "succeeded", paid, None, "")
    assert settle_payment(ledger, bad, row, alarm=False).status == "invalid"
    assert ledger.balance(acc) == 0
    assert "amount_invalid" in kinds(ledger)
    text = next(e["text"] for e in ledger.events() if e["kind"] == "amount_invalid")
    assert info.id in text and "решает владелец" in text and "кабинете ЮKassa" in text
    assert "release-payment" not in text


async def test_settle_lower_amount_credits_paid_part(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    yk.pay(info.id, amount=10000)
    paid = await yk.get_payment(info.id)
    assert settle_payment(ledger, paid, row, alarm=False) == Settled("credited", 10000)
    assert ledger.balance(acc) == 10000
    assert "amount_mismatch" in kinds(ledger)
    assert ledger.payment(info.id).amount == 10000  # предел возврата — от зачисленного


async def test_settle_requires_succeeded_status(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    with pytest.raises(ValueError):
        settle_payment(ledger, await yk.get_payment(info.id), row, alarm=True)
    assert ledger.balance(acc) == 0


async def test_settle_alarm_queues_one_owner_notice_only_when_asked(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    bad = PaymentInfo(info.id, "succeeded", 99900, None, "")
    settle_payment(ledger, bad, row, alarm=False)
    assert ledger.unsent_notices() == []  # Ревизор: находка в отчёт, не в очередь
    for _ in range(3):
        settle_payment(ledger, bad, row, alarm=True)
    notices = ledger.unsent_notices()
    assert len(notices) == 1 and info.id in notices[0]["text"]
    assert kinds(ledger).count("amount_invalid") == 1  # повтор сверки не шумит


async def test_settle_paid_after_cancel_is_not_credited(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    yk.pay(info.id)
    ledger.mark_payment(info.id, "canceled")
    paid = await yk.get_payment(info.id)
    assert settle_payment(ledger, paid, row, alarm=False).status == "invalid"
    assert ledger.balance(acc) == 0


async def test_settle_accepts_row_failed_by_us_and_paid_later(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    ledger.fail_payment(row.row_id)
    yk.pay(info.id)
    paid = await yk.get_payment(info.id)
    assert settle_payment(ledger, paid, row, alarm=True).status == "credited"
    assert ledger.balance(acc) == 30000


# --- check_row: единственная проверка строки по ЮKassa ---


async def test_check_row_waiting_canceled_credited(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    assert await check_row(ledger, yk, row, alarm=True) == "waiting"
    yk.pay(info.id)
    assert await check_row(ledger, yk, row, alarm=True) == "credited"
    assert await check_row(ledger, yk, row, alarm=True) == "already"
    assert ledger.balance(acc) == 30000
    other = ledger.create_account("h2")
    info2, row2 = await make_payment_row(ledger, yk, other)
    yk.cancel(info2.id)
    assert await check_row(ledger, yk, row2, alarm=True) == "canceled"
    assert ledger.payment(info2.id).status == "canceled"
    assert ledger.open_payment(other) is None


async def test_check_row_invalid_when_amount_is_bad(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    yk.pay(info.id, amount=99900)
    assert await check_row(ledger, yk, row, alarm=True) == "invalid"
    assert ledger.balance(acc) == 0


async def test_check_row_failure_propagates_and_is_counted(ledger, yk, acc):
    _, row = await make_payment_row(ledger, yk, acc)
    yk.down = True
    with pytest.raises(YooKassaUnavailable):
        await check_row(ledger, yk, row, alarm=True)
    assert ledger.touch_payment_check(row.row_id, False) == 2  # сбой check_row учтён
    assert ledger.balance(acc) == 0


async def test_check_row_wrong_id_in_reply_is_invalid(ledger, yk, acc):
    info, row = await make_payment_row(ledger, yk, acc)
    yk.pay(info.id)
    yk.reply_id_override = "другой"
    assert await check_row(ledger, yk, row, alarm=True) == "invalid"
    assert ledger.balance(acc) == 0


async def test_check_row_row_without_remote_id_waits(ledger, yk, acc):
    row_id = ledger.reserve_payment(acc, 30000)
    assert (
        await check_row(ledger, yk, ledger.payment_by_row(row_id), alarm=True)
        == "waiting"
    )
    assert yk.calls.get("get_payment", 0) == 0


# --- счета ---


async def test_invoice_waiting_then_paid_credits_once(ledger, yk, acc):
    inv, row = await make_invoice_row(ledger, yk, acc)
    assert await check_row(ledger, yk, row, alarm=True) == "waiting"
    paid_id = yk.pay_invoice(inv.id)
    assert await check_row(ledger, yk, row, alarm=True) == "credited"
    assert ledger.payment_by_row(row.row_id).paid_payment_id == paid_id
    assert (
        await check_row(ledger, yk, ledger.payment_by_row(row.row_id), alarm=True)
        == "already"
    )
    assert ledger.balance(acc) == 30000
    assert ledger.payment(paid_id).row_id == row.row_id  # возврат найдёт строку


async def test_invoice_lower_payment_credits_paid_part(ledger, yk, acc):
    inv, row = await make_invoice_row(ledger, yk, acc)
    yk.pay_invoice(inv.id, amount=10000)
    assert await check_row(ledger, yk, row, alarm=True) == "credited"
    assert ledger.balance(acc) == 10000


async def test_invoice_canceled_closes_row(ledger, yk, acc):
    inv, row = await make_invoice_row(ledger, yk, acc)
    yk.cancel_invoice(inv.id)
    assert await check_row(ledger, yk, row, alarm=True) == "canceled"
    assert ledger.open_payment(acc) is None


async def test_invoice_naming_a_gateway_payment_credits_nothing_twice(ledger, yk, acc):
    other = ledger.create_account("h2")
    info, _ = await make_payment_row(ledger, yk, other)  # обычный платёж шлюза
    yk.pay(info.id)
    inv, row = await make_invoice_row(ledger, yk, acc)
    yk.invoices[inv.id].payment_id = info.id  # ответ счёта называет чужой платёж шлюза
    yk.invoices[inv.id].status = "succeeded"
    assert await check_row(ledger, yk, row, alarm=True) == "invalid"
    assert "invoice_payment_conflict" in kinds(ledger)
    assert ledger.balance(acc) == 0 and ledger.balance(other) == 0
    assert (
        ledger.payment(info.id).account_id == other
    )  # платёж остался за своей строкой


async def test_invoice_payment_not_yet_succeeded_is_not_linked(ledger, yk, acc):
    inv, row = await make_invoice_row(ledger, yk, acc)
    paid_id = yk.pay_invoice(inv.id)
    yk.payments[paid_id].status = "canceled"  # попытка оплаты отклонена
    assert await check_row(ledger, yk, row, alarm=True) == "waiting"
    assert ledger.payment_by_row(row.row_id).paid_payment_id is None
    assert ledger.open_payment(acc) is not None  # счёт ещё можно оплатить заново


async def test_invoice_failure_of_either_call_is_failure_not_orphan(ledger, yk, acc):
    inv, row = await make_invoice_row(ledger, yk, acc)
    yk.pay_invoice(inv.id)
    yk.down = True
    with pytest.raises(YooKassaUnavailable):
        await check_row(ledger, yk, row, alarm=True)
    yk.down = False
    assert await check_row(ledger, yk, row, alarm=True) == "credited"


async def test_check_row_registered_payment_helper_row(ledger, yk, acc):
    register_payment(ledger, acc, "p-direct", 10000, "https://pay.test/x")
    yk.payments["p-direct"] = PaymentInfo("p-direct", "pending", 10000, None, "")
    yk.created_at["p-direct"] = datetime.now(UTC)
    row = ledger.payment("p-direct")
    assert await check_row(ledger, yk, row, alarm=True) == "waiting"


# --- платёж тестового магазина: деньги зачисляются как обычно, но след остаётся ---


async def test_settle_notes_a_test_shop_payment_once(ledger, yk, acc):
    for _ in range(2):
        info, row = await make_payment_row(ledger, yk, acc)
        paid = PaymentInfo(info.id, "succeeded", 30000, None, "", test=True)
        assert settle_payment(ledger, paid, row, alarm=True).status == "credited"
    assert ledger.balance(acc) == 60000  # зачисление не изменилось
    assert kinds(ledger).count("test_payment_credited") == 1
    assert ledger.saw_test_payment() is True


@pytest.mark.parametrize("mark", [False, None])
async def test_settle_live_or_unmarked_payment_leaves_no_test_trace(
    ledger, yk, acc, mark
):
    info, row = await make_payment_row(ledger, yk, acc)
    paid = PaymentInfo(info.id, "succeeded", 30000, None, "", test=mark)
    assert settle_payment(ledger, paid, row, alarm=True).status == "credited"
    assert "test_payment_credited" not in kinds(ledger)
    assert ledger.saw_test_payment() is False


async def test_settle_refused_test_payment_leaves_no_test_trace(ledger, yk, acc):
    """Не зачислен — значит тестовых денег на счетах нет."""
    info, row = await make_payment_row(ledger, yk, acc)
    bad = PaymentInfo(info.id, "succeeded", 99900, None, "", test=True)
    assert settle_payment(ledger, bad, row, alarm=True).status == "invalid"
    assert ledger.saw_test_payment() is False


async def test_test_mark_survives_a_crash_right_after_the_credit(
    ledger, yk, acc, monkeypatch
):
    """Процесс умер сразу после зачисления: признак уже записан, и квитанции
    не назовут тестовые деньги настоящими."""
    info, row = await make_payment_row(ledger, yk, acc)
    paid = PaymentInfo(info.id, "succeeded", 30000, None, "", test=True)
    real = ledger.credit_payment

    def credit_then_die(*args):
        real(*args)
        raise KeyboardInterrupt

    monkeypatch.setattr(ledger, "credit_payment", credit_then_die)
    with pytest.raises(KeyboardInterrupt):
        settle_payment(ledger, paid, row, alarm=True)
    assert ledger.saw_test_payment() is True


async def test_test_mark_is_learned_from_an_already_credited_payment(ledger, yk, acc):
    """Платёж зачислен до того, как шлюз научился читать признак: повторная
    сверка его узнаёт."""
    info, row = await make_payment_row(ledger, yk, acc)
    plain = PaymentInfo(info.id, "succeeded", 30000, None, "")
    assert settle_payment(ledger, plain, row, alarm=True).status == "credited"
    assert ledger.saw_test_payment() is False
    marked = PaymentInfo(info.id, "succeeded", 30000, None, "", test=True)
    assert settle_payment(ledger, marked, row, alarm=True).status == "already"
    assert ledger.saw_test_payment() is True
