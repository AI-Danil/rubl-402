import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from helpers import Clock, age_payment, make_cashier, register_payment

from rubl402 import cashier as cashier_module
from rubl402.cashier import (
    CHECKS_PER_MINUTE_PER_SOURCE,
    CREATES_PER_HOUR_PER_SOURCE,
    CREATING_TTL,
    CREDITED_WINDOW_S,
    DESCRIPTION_PREFIX,
    PaymentsDisabled,
    TopupUnavailable,
    own_prefix,
)
from rubl402.guard import GuardError
from rubl402.ledger import Ledger
from rubl402.yookassa import (
    CreateRejected,
    YooKassaError,
    YooKassaUnavailable,
)


def kinds(ledger):
    return [e["kind"] for e in ledger.events()]


# --- расчёты ---


async def test_pay_then_settle_credits(cashier, yk, ledger, acc, clock):
    t = await cashier.create_topup(acc, "p300")
    assert await cashier.settle_pending(acc) == "waiting"
    yk.pay(t.payment_id)
    clock.advance(11)
    assert await cashier.settle_pending(acc) == "credited"
    assert ledger.balance(acc) == 30000


async def test_second_topup_returns_same_link(cashier, acc):
    a = await cashier.topup(acc, "хочу пополнить")
    b = await cashier.topup(acc, "ещё раз")
    assert a.payment_id == b.payment_id and a.url == b.url and a.url


async def test_canceled_payment(cashier, yk, acc):
    t = await cashier.create_topup(acc, "p300")
    yk.cancel(t.payment_id)
    assert await cashier.settle_pending(acc) == "canceled"


async def test_amount_from_yookassa_wins(cashier, yk, ledger, acc):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id, amount=10000)
    await cashier.settle_pending(acc)
    assert ledger.balance(acc) == 10000
    assert any(e["kind"] == "amount_mismatch" for e in ledger.events())


async def test_amount_above_requested_is_not_credited(cashier, yk, ledger, acc):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id, amount=5_000_000_00)
    assert await cashier.settle_pending(acc) == "unavailable"
    assert ledger.balance(acc) == 0
    assert any(e["kind"] == "amount_invalid" for e in ledger.events())


async def test_zero_amount_from_yookassa_is_not_credited(cashier, yk, ledger, acc):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id, amount=0)
    await cashier.settle_pending(acc)
    assert ledger.balance(acc) == 0
    assert any(e["kind"] == "amount_invalid" for e in ledger.events())


async def test_wrong_payment_id_in_reply_is_not_credited(cashier, yk, ledger, acc):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    yk.reply_id_override = "другой"
    await cashier.settle_pending(acc)
    assert ledger.balance(acc) == 0


async def test_settle_survives_restart(tmp_path, yk):
    path = str(tmp_path / "l.db")
    l1 = Ledger(path)
    acc = l1.create_account("h")
    t = await make_cashier(l1, yk).create_topup(acc, "p300")
    yk.pay(t.payment_id)
    l1.close()
    l2 = Ledger(path)
    try:
        assert await make_cashier(l2, yk).settle_pending(acc) == "credited"
        assert l2.balance(acc) == 30000
    finally:
        l2.close()


async def test_yookassa_down(cashier, yk, acc):
    yk.down = True
    assert await cashier.settle_pending(acc) in ("none", "unavailable")
    with pytest.raises(YooKassaUnavailable):
        await cashier.create_topup(acc, "p300")


async def test_pending_with_yookassa_down_keeps_link(cashier, yk, ledger, acc, clock):
    t = await cashier.topup(acc, "пополни")
    yk.down = True
    clock.advance(11)
    assert await cashier.settle_pending(acc) == "unavailable"
    clock.advance(11)
    again = await cashier.topup(acc, "пополни")
    assert again.payment_id == t.payment_id and again.url == t.url
    assert "ЮKassa временно недоступна" in again.message
    assert "повторно платить не нужно" in again.message


async def test_unexpected_error_inside_settle_is_event_and_unavailable(
    cashier, ledger, acc, monkeypatch
):
    await cashier.topup(acc, "пополни")

    async def boom(*args, **kwargs):
        raise RuntimeError("секрет не в тексте")

    monkeypatch.setattr(cashier_module, "check_row", boom)
    assert await cashier.settle_pending(acc) == "unavailable"
    event = next(e for e in ledger.events() if e["kind"] == "cashier_error")
    assert "RuntimeError" in event["text"] and "секрет" not in event["text"]


async def test_cancelled_error_is_not_swallowed(cashier, acc, monkeypatch):
    await cashier.topup(acc, "пополни")

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(cashier_module, "check_row", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await cashier.settle_pending(acc)


async def test_invalid_payment_needs_owner(cashier, yk, ledger, acc, clock):
    t = await cashier.topup(acc, "пополни")
    yk.pay(t.payment_id, amount=99900)
    assert await cashier.settle_pending(acc) == "unavailable"
    clock.advance(11)
    with pytest.raises(GuardError, match="платёж требует проверки владельца"):
        await cashier.topup(acc, "пополни")
    assert ledger.balance(acc) == 0
    assert len(ledger.unsent_notices()) == 1  # владельцу одно уведомление


async def test_topup_right_after_credit_creates_no_new_payment(
    cashier, yk, ledger, acc
):
    t = await cashier.topup(acc, "пополни")
    yk.pay(t.payment_id)
    again = await cashier.topup(acc, "пополни")
    assert again.credited is True and again.url == "" and len(yk.payments) == 1
    assert ledger.balance(acc) == t.amount


async def test_two_parallel_topups_create_one_payment(cashier, yk, acc):
    a, b = await asyncio.gather(cashier.topup(acc, "1"), cashier.topup(acc, "2"))
    assert a.payment_id == b.payment_id and len(yk.payments) == 1


async def test_cancelled_request_does_not_lead_to_second_payment(cashier, yk, acc):
    yk.create_delay = 0.1
    first = asyncio.create_task(cashier.topup(acc, "пополни"))
    await asyncio.sleep(0.03)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    with pytest.raises(GuardError, match="создаётся"):
        await cashier.topup(acc, "пополни")
    await asyncio.sleep(0.15)
    again = await cashier.topup(acc, "пополни")
    assert len(yk.payments) == 1 and again.payment_id in yk.payments and again.url


async def test_orphan_chain_failure_is_recorded(cashier, yk, ledger, acc):
    yk.create_delay = 0.1
    yk.fail_create = CreateRejected("отказ после отмены запроса")
    first = asyncio.create_task(cashier.topup(acc, "пополни"))
    await asyncio.sleep(0.03)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    await asyncio.sleep(0.15)
    assert "cashier_error" in kinds(ledger)
    assert ledger.open_payment(acc) is None  # отказ освободил счёт


async def test_creation_limit_is_per_source_for_accounts_without_credit(ledger, yk):
    c = make_cashier(ledger, yk)
    for i in range(CREATES_PER_HOUR_PER_SOURCE):
        await c.topup(ledger.create_account(f"h{i}"), "пополни", source="10.0.0.1")
    with pytest.raises(TopupUnavailable):
        await c.topup(ledger.create_account("ещё один"), "пополни", source="10.0.0.1")
    other = await c.topup(
        ledger.create_account("честный"), "пополни", source="10.0.0.2"
    )
    assert other.url


async def test_creation_limit_has_no_overshoot_under_concurrency(ledger, yk):
    c = make_cashier(ledger, yk)
    accounts = [ledger.create_account(f"h{i}") for i in range(10)]
    results = await asyncio.gather(
        *(c.topup(a, "пополни", source="10.0.0.1") for a in accounts),
        return_exceptions=True,
    )
    assert sum(isinstance(r, TopupUnavailable) for r in results) == 10 - 3
    assert len(yk.payments) == CREATES_PER_HOUR_PER_SOURCE


async def test_credited_account_is_not_limited_by_source(ledger, yk, acc_with_10000):
    c = make_cashier(ledger, yk)
    other = acc_with_10000  # у счёта уже есть зачисление
    for _ in range(CREATES_PER_HOUR_PER_SOURCE + 2):
        t = await c.create_topup(other, "p100", source="10.0.0.1")
        yk.cancel(t.payment_id)
        ledger.mark_payment(t.payment_id, "canceled")
    assert len(yk.payments) == CREATES_PER_HOUR_PER_SOURCE + 2


async def test_no_second_link_after_auditor_credited(cashier, yk, ledger, acc):
    t = await cashier.topup(acc, "пополни")
    yk.pay(t.payment_id)
    ledger.credit_payment(t.payment_id, t.amount)  # зачислил Ревизор
    again = await cashier.topup(acc, "пополни")
    assert again.credited is True and again.url == "" and len(yk.payments) == 1
    ledger.charge(acc, 500, "search")
    third = await cashier.topup(acc, "пополни")
    assert third.url and len(yk.payments) == 2


async def test_credited_is_repeated_within_window(cashier, yk, ledger, acc, clock):
    t = await cashier.topup(acc, "пополни")
    yk.pay(t.payment_id)
    first = await cashier.topup(acc, "пополни")
    second = await cashier.topup(acc, "пополни")
    assert first.credited and second.credited and len(yk.payments) == 1
    entry = ledger.charge(acc, 500, "search")
    ledger.reverse(entry)  # отменённое списание не в счёт
    third = await cashier.topup(acc, "пополни")
    assert third.credited and len(yk.payments) == 1
    clock.advance(CREDITED_WINDOW_S + 1)
    fresh = await cashier.topup(acc, "пополни")
    assert fresh.url and not fresh.credited and len(yk.payments) == 2


async def test_old_unannounced_credit_does_not_hide_a_new_link(
    cashier, yk, ledger, acc
):
    t = await cashier.topup(acc, "пополни")
    yk.pay(t.payment_id)
    ledger.credit_payment(t.payment_id, t.amount)
    with ledger._tx() as db:  # зачислено давно, покупатель так ничего и не потратил
        db.execute(
            "UPDATE payments SET credited_at = ?",
            ((datetime.now(UTC) - timedelta(days=2)).isoformat(),),
        )
    fresh = await cashier.topup(acc, "пополни")
    assert fresh.url and not fresh.credited


async def test_fallback_package_covers_needed_price(cashier, yk, ledger, acc):
    t = await cashier.topup(acc, "пополни", needed=15000)
    assert t.amount == 30000
    yk.pay(t.payment_id, amount=10000)  # оплатили меньше, чем нужно
    again = await cashier.topup(acc, "пополни", needed=15000)
    assert ledger.balance(acc) == 10000
    assert again.url and not again.credited  # баланса не хватает: новая ссылка


async def test_fallback_package_choice(cashier, ledger):
    for i, (needed, expected) in enumerate(
        [(0, 10000), (100, 10000), (10000, 10000), (10001, 30000), (99_999_999, 100000)]
    ):
        acc = ledger.create_account(f"pk{i}")
        got = await cashier.topup(acc, "пополни", needed=needed, source=f"10.0.1.{i}")
        assert got.amount == expected, needed


async def test_pending_check_is_throttled_per_account(cashier, yk, acc, clock):
    await cashier.topup(acc, "пополни")
    before = yk.calls.get("get_payment", 0)
    for _ in range(120):
        await cashier.settle_pending(acc)
    assert yk.calls.get("get_payment", 0) - before <= 1
    clock.advance(11)
    await cashier.settle_pending(acc)
    assert yk.calls.get("get_payment", 0) - before == 2


async def test_throttled_check_answers_checking_with_calm_text(cashier, acc):
    t = await cashier.topup(acc, "пополни")
    await cashier.settle_pending(acc)
    assert await cashier.settle_pending(acc) == "checking"
    again = await cashier.topup(acc, "пополни")
    assert again.payment_id == t.payment_id
    assert "Оплата проверяется" in again.message
    assert "повторно не платите" in again.message
    assert "через 10 секунд" in again.message


async def test_check_limit_per_source(ledger, yk):
    c = make_cashier(ledger, yk)
    accounts = []
    for i in range(CHECKS_PER_MINUTE_PER_SOURCE + 1):
        acc = ledger.create_account(f"h{i}")
        register_payment(ledger, acc, f"pay-{i}", 10000, "https://pay.test/x")
        yk.payments[f"pay-{i}"] = _pending(f"pay-{i}")
        yk.created_at[f"pay-{i}"] = datetime.now(UTC)
        accounts.append(acc)
    results = [await c.settle_pending(a, source="10.0.0.9") for a in accounts]
    assert results[:-1] == ["waiting"] * CHECKS_PER_MINUTE_PER_SOURCE
    assert results[-1] == "checking"
    assert yk.calls["get_payment"] == CHECKS_PER_MINUTE_PER_SOURCE
    calls = yk.calls["get_payment"]
    honest = ledger.create_account("честный")
    register_payment(ledger, honest, "pay-honest", 10000, "https://pay.test/y")
    yk.payments["pay-honest"] = _pending("pay-honest")
    yk.created_at["pay-honest"] = datetime.now(UTC)
    assert await c.settle_pending(honest, source="10.0.0.8") == "waiting"
    assert yk.calls["get_payment"] == calls + 1


def _pending(payment_id, amount=10000):
    from rubl402.yookassa import PaymentInfo

    return PaymentInfo(payment_id, "pending", amount, "https://pay.test/x", "")


async def test_foreign_checks_do_not_block_honest_payer(ledger, yk):
    clock = Clock()
    c = make_cashier(ledger, yk, clock=clock)
    foreign = []
    for i in range(12):
        acc = ledger.create_account(f"f{i}")
        register_payment(ledger, acc, f"pay-f{i}", 10000, "https://pay.test/x")
        yk.payments[f"pay-f{i}"] = _pending(f"pay-f{i}")
        yk.created_at[f"pay-f{i}"] = datetime.now(UTC)
        foreign.append((acc, f"10.0.0.{i % 4}"))
    honest = ledger.create_account("честный")
    t = await c.create_topup(honest, "p300", source="10.0.0.99")
    for _ in range(10):
        for acc, source in foreign:
            await c.settle_pending(acc, source=source)
        clock.advance(11)
    yk.pay(t.payment_id)
    assert await c.settle_pending(honest, source="10.0.0.99") == "credited"
    assert ledger.balance(honest) == 30000


async def test_only_definite_failure_does_not_spend_limit(ledger, yk):
    c = make_cashier(ledger, yk)
    yk.fail_create = CreateRejected("отказ до создания")
    for i in range(5):
        with pytest.raises(YooKassaError):
            await c.topup(ledger.create_account(f"h{i}"), "пополни", source="10.0.0.1")
    yk.fail_create = None
    after = await c.topup(ledger.create_account("после"), "пополни", source="10.0.0.1")
    assert after.url


async def test_guard_refusal_does_not_spend_limit(ledger, yk):
    c = make_cashier(ledger, yk)
    acc = ledger.create_account("h")
    with pytest.raises(GuardError):
        await c.create_topup(acc, "нет-такого-пакета", source="10.0.0.1")
    for i in range(CREATES_PER_HOUR_PER_SOURCE):
        await c.topup(ledger.create_account(f"x{i}"), "пополни", source="10.0.0.1")


async def test_unknown_outcome_spends_limit(ledger, yk):
    c = make_cashier(ledger, yk)
    yk.down = True
    for i in range(CREATES_PER_HOUR_PER_SOURCE):
        with pytest.raises(YooKassaUnavailable):
            await c.topup(ledger.create_account(f"h{i}"), "пополни", source="10.0.0.1")
    yk.down = False
    with pytest.raises(TopupUnavailable):
        await c.topup(ledger.create_account("ещё один"), "пополни", source="10.0.0.1")


async def test_lost_create_reply_keeps_row_reserved(cashier, yk, ledger, acc):
    yk.lose_create_reply = True
    with pytest.raises(YooKassaUnavailable):
        await cashier.topup(acc, "пополни")
    assert ledger.open_payment(acc).status == "creating"
    assert len(yk.payments) == 1
    yk.lose_create_reply = False
    with pytest.raises(GuardError, match="создаётся"):
        await cashier.topup(acc, "пополни")  # второго платежа нет
    assert len(yk.payments) == 1


async def test_stale_creating_row_notifies_owner_once_and_stays_reserved(
    cashier, yk, ledger, acc
):
    row_id = ledger.reserve_payment(acc, 10000)
    age_payment(ledger, row_id=row_id, minutes=CREATING_TTL.total_seconds() / 60 + 1)
    for _ in range(3):
        with pytest.raises(GuardError, match="создаётся"):
            await cashier.topup(acc, "пополни")
    assert await cashier.settle_pending(acc) == "none"
    notices = ledger.unsent_notices()
    assert len(notices) == 1 and "неучтённый платёж" in notices[0]["text"]
    assert ledger.open_payment(acc).status == "creating"  # не закрыта


async def test_young_creating_row_has_no_notice(cashier, ledger, acc):
    ledger.reserve_payment(acc, 10000)
    with pytest.raises(GuardError):
        await cashier.topup(acc, "пополни")
    assert ledger.unsent_notices() == []


async def test_late_reply_on_closed_row_gives_no_link(ledger, yk, acc):
    c = make_cashier(ledger, yk)
    yk.create_delay = 0.05
    task = asyncio.create_task(c.topup(acc, "пополни"))
    await asyncio.sleep(0.01)
    ledger.fail_payment(ledger.open_payment(acc).row_id)
    with pytest.raises(YooKassaError):
        await task
    assert len(yk.payments) == 1
    (late_id,) = yk.payments
    assert ledger.payment(late_id) is not None  # идентификатор запомнен
    notice = ledger.unsent_notices()[0]["text"]
    assert late_id in notice and "не выдан покупателю" in notice
    yk.create_delay = 0
    again = await c.topup(acc, "пополни")
    third = await c.topup(acc, "пополни")
    assert again.payment_id == third.payment_id and len(yk.payments) == 2
    assert again.payment_id != late_id


async def test_two_cashiers_one_database_create_one_payment(ledger, yk, acc):
    yk.create_delay = 0.05
    a, b = make_cashier(ledger, yk), make_cashier(ledger, yk)
    results = await asyncio.gather(
        a.topup(acc, "1"), b.topup(acc, "2"), return_exceptions=True
    )
    assert len(yk.payments) == 1
    assert sum(isinstance(r, GuardError) for r in results) == 1


async def test_payment_credited_by_auditor_meanwhile_gives_no_new_link(
    cashier, yk, ledger, acc
):
    t = await cashier.topup(acc, "пополни")
    yk.pay(t.payment_id)
    yk.on_get_payment = lambda: ledger.credit_payment(t.payment_id, t.amount)
    again = await cashier.topup(acc, "пополни")
    assert again.credited is True and again.url == "" and len(yk.payments) == 1
    assert ledger.balance(acc) == t.amount


async def test_final_yookassa_error_on_create_frees_account_at_once(
    cashier, yk, ledger, acc
):
    yk.fail_create = CreateRejected("отказ до создания")
    with pytest.raises(YooKassaError):
        await cashier.create_topup(acc, "p300")
    assert ledger.open_payment(acc) is None


async def test_response_without_link_closes_row_and_alarms(cashier, yk, ledger, acc):
    yk.omit_url = True
    with pytest.raises(YooKassaError):
        await cashier.create_topup(acc, "p300")
    (pid,) = yk.payments
    assert ledger.open_payment(acc) is None  # счёт не заблокирован
    assert ledger.payment(pid) is not None  # id запомнен: оплаченный зачислит сверка
    assert "без ссылки" in ledger.unsent_notices()[0]["text"]
    yk.pay(pid)
    row = ledger.payment(pid)
    assert row.status == "failed"


async def test_attach_failure_puts_payment_id_in_alarm(
    cashier, yk, ledger, acc, monkeypatch
):
    def broken(*args, **kwargs):
        raise RuntimeError("диск")

    monkeypatch.setattr(ledger, "attach_payment", broken)
    with pytest.raises(RuntimeError):
        await cashier.create_topup(acc, "p300")
    (pid,) = yk.payments
    assert any(pid in n["text"] for n in ledger.unsent_notices())


async def test_description_carries_gateway_tag(ledger, yk, acc):
    c = make_cashier(ledger, yk, topup_mode="invoice")
    await c.create_topup(acc, "p300")
    description = yk.invoice_requests[0]["description"]
    assert description.startswith(own_prefix(ledger.gateway_tag()))
    assert description.startswith(DESCRIPTION_PREFIX) and len(description) <= 128


async def test_unknown_package_is_guard_error(cashier, acc):
    with pytest.raises(GuardError, match="пакет"):
        await cashier.create_topup(acc, "нет-такого")


async def test_topup_amount_comes_from_price_list_only(cashier, yk, acc):
    t = await cashier.create_topup(acc, "p1000")
    assert t.amount == 100000 and yk.payments[t.payment_id].amount == 100000


# --- ошибка «receipt» тестового магазина ---


async def test_receipt_refusal_is_survived_with_owner_event(cashier, yk, ledger, acc):
    yk.receipt_required = True
    with pytest.raises(PaymentsDisabled) as exc:
        await cashier.topup(acc, "пополни")
    assert isinstance(
        exc.value, YooKassaUnavailable
    )  # шлюз ответит «оплата временно недоступна»
    assert "receipt_required" in kinds(ledger)
    assert ledger.open_payment(acc) is None  # создания не было: счёт свободен
    assert yk.payments == {}
    with pytest.raises(PaymentsDisabled):
        await cashier.topup(acc, "ещё раз")
    assert (
        len(ledger.unsent_notices()) == 1
    )  # владельцу один раз, а не на каждый запрос
    assert (
        "receipt" in ledger.unsent_notices()[0]["text"].lower()
        or "чек" in (ledger.unsent_notices()[0]["text"])
    )


async def test_receipt_refusal_does_not_spend_limit(ledger, yk):
    c = make_cashier(ledger, yk)
    yk.receipt_required = True
    for i in range(5):
        with pytest.raises(PaymentsDisabled):
            await c.topup(ledger.create_account(f"h{i}"), "пополни", source="10.0.0.1")
    yk.receipt_required = False
    assert (
        await c.topup(ledger.create_account("потом"), "пополни", source="10.0.0.1")
    ).url


# --- режим счетов ---


async def test_invalid_topup_mode_is_refused(ledger, yk):
    with pytest.raises(ValueError, match="topup_mode"):
        make_cashier(ledger, yk, topup_mode="что-то")


async def test_invoice_mode_creates_invoice_with_one_item_cart(ledger, yk, acc):
    c = make_cashier(ledger, yk, topup_mode="invoice")
    before = datetime.now(UTC)
    t = await c.create_topup(acc, "p300")
    assert t.payment_id.startswith("in-") and t.url and t.amount == 30000
    assert yk.calls.get("create_payment", 0) == 0  # create_payment не зовётся
    request = yk.invoice_requests[0]
    assert request["amount"] == 30000
    assert request["cart"] == [{"description": "300 ₽", "price": 30000, "quantity": 1}]
    days = (request["expires_at"] - before).total_seconds() / 86400
    assert 6.99 < days < 7.01
    row = ledger.open_payment(acc)
    assert row.kind == "invoice" and row.payment_id == t.payment_id
    assert t.message.startswith("Счёт на 300 ₽: покажите ссылку человеку")
    assert "„нужна оплата“" in t.message


async def test_invoice_pay_then_settle_credits_once(ledger, yk, acc, clock):
    c = make_cashier(ledger, yk, topup_mode="invoice", clock=clock)
    t = await c.topup(acc, "пополни")
    assert await c.settle_pending(acc) == "waiting"
    yk.pay_invoice(t.payment_id)
    clock.advance(11)
    assert await c.settle_pending(acc) == "credited"
    assert ledger.balance(acc) == t.amount
    again = await c.topup(acc, "пополни")
    assert again.credited and again.url == "" and len(yk.invoices) == 1
    assert ledger.balance(acc) == t.amount  # второго зачисления нет


async def test_invoice_waiting_text(ledger, yk, acc):
    c = make_cashier(ledger, yk, topup_mode="invoice")
    t = await c.topup(acc, "пополни")
    again = await c.topup(acc, "пополни")
    assert again.payment_id == t.payment_id
    assert "счёт ждёт оплаты" in again.message


async def test_invoice_mode_survives_receipt_free_shop(ledger, yk, acc):
    yk.receipt_required = (
        True  # магазин хакатона: create_payment отказывает, счета работают
    )
    c = make_cashier(ledger, yk, topup_mode="invoice")
    assert (await c.topup(acc, "пополни")).url


async def test_old_invoice_row_is_checked_in_payment_mode(ledger, yk, acc, clock):
    inv_cashier = make_cashier(ledger, yk, topup_mode="invoice", clock=clock)
    t = await inv_cashier.topup(acc, "пополни")
    yk.pay_invoice(t.payment_id)
    plain = make_cashier(ledger, yk, topup_mode="payment", clock=clock)
    assert await plain.settle_pending(acc) == "credited"
    assert ledger.balance(acc) == t.amount


async def test_invoice_unknown_outcome_keeps_row_creating(ledger, yk, acc):
    c = make_cashier(ledger, yk, topup_mode="invoice")
    yk.lose_create_reply = True
    with pytest.raises(YooKassaUnavailable):
        await c.topup(acc, "пополни")
    assert ledger.open_payment(acc).status == "creating"
    assert ledger.open_payment(acc).kind == "invoice"


async def test_fail_payment_on_invoice_row_frees_account_and_late_payment_credits(
    ledger, yk, acc, clock
):
    c = make_cashier(ledger, yk, topup_mode="invoice", clock=clock)
    t = await c.topup(acc, "пополни")
    ledger.fail_payment(ledger.open_payment(acc).row_id)
    assert ledger.open_payment(acc) is None
    yk.pay_invoice(t.payment_id)  # оплатили закрытый нами счёт
    from rubl402.settlement import check_row

    assert (
        await check_row(ledger, yk, ledger.payment(t.payment_id), alarm=False)
        == "credited"
    )
    assert ledger.balance(acc) == t.amount


# --- вопросы без модели ---


async def test_support_without_model_reports_state(cashier, yk, ledger, acc):
    text = await cashier.support(acc, "где мои деньги?")
    assert "Баланс" in text
    await cashier.topup(acc, "пополни")
    text = await cashier.support(acc, "где мои деньги?")
    assert "ждёт оплаты" in text
