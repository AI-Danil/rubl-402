import asyncio

from helpers import make_cashier

from rubl402.gateway import Gateway


def make_gateway(ledger, prices, upstream, cashier):
    return Gateway(ledger, prices, upstream, cashier)


async def test_payment_flow_from_402_to_first_paid_call(
    ledger, prices, upstream, yk, clock, acc
):
    cashier = make_cashier(ledger, yk, clock=clock)
    gw = make_gateway(ledger, prices, upstream, cashier)
    first = await gw.call(acc, "search", {}, source="10.0.0.1")
    assert first.is_error and first.structured["error"] == "payment_required"
    assert "r402_topup" in first.structured["next_step"]
    assert upstream.calls == []  # продавец не вызывался, пока не оплачено
    topup = await gw.call(acc, "r402_topup", {"request": "пополни"}, source="10.0.0.1")
    assert not topup.is_error and topup.structured["payment_url"]
    (payment_id,) = yk.payments
    assert topup.structured["payment_id"] == payment_id
    waiting = await gw.call(acc, "search", {}, source="10.0.0.1")
    assert waiting.is_error and waiting.structured["payment_url"]  # ссылка та же
    yk.pay(payment_id)
    clock.advance(11)
    paid = await gw.call(acc, "search", {}, source="10.0.0.1")
    assert not paid.is_error and upstream.calls == [("search", {})]
    assert ledger.balance(acc) == 10000 - 500  # списано ровно 500
    assert len(yk.payments) == 1  # второго платежа не создавалось


async def test_invoice_flow_without_model(ledger, prices, upstream, yk, clock, acc):
    yk.receipt_required = True  # как тестовый магазин хакатона
    cashier = make_cashier(ledger, yk, clock=clock, topup_mode="invoice")
    gw = make_gateway(ledger, prices, upstream, cashier)
    assert (await gw.call(acc, "search", {})).is_error
    topup = await gw.call(acc, "r402_topup", {"request": "пополни"})
    assert not topup.is_error and "Счёт на" in topup.text
    (invoice_id,) = yk.invoices
    assert topup.structured["payment_id"] == invoice_id
    yk.pay_invoice(invoice_id)
    clock.advance(11)
    paid = await gw.call(acc, "search", {})
    assert not paid.is_error and ledger.balance(acc) == 9500
    # платёж по счёту вернули и сверили второй раз: баланс не удваивается
    again = await gw.call(acc, "search", {})
    assert not again.is_error and ledger.balance(acc) == 9000


async def test_receipt_refusal_is_survived_by_gateway(
    ledger, prices, upstream, yk, clock, acc
):
    yk.receipt_required = True
    cashier = make_cashier(ledger, yk, clock=clock)
    gw = make_gateway(ledger, prices, upstream, cashier)
    out = await gw.call(acc, "r402_topup", {"request": "пополни"})
    assert out.is_error and "оплата временно недоступна" in out.text
    assert "http" not in out.text and "receipt" not in out.text.lower()
    assert any(e["kind"] == "receipt_required" for e in ledger.events())
    assert ledger.unsent_notices()  # владельцу сообщено
    assert (await gw.call(acc, "r402_balance", {})).text.startswith("Баланс")  # жив


async def test_credited_is_repeated_not_a_second_link(
    ledger, prices, upstream, yk, clock, acc
):
    cashier = make_cashier(ledger, yk, clock=clock)
    gw = make_gateway(ledger, prices, upstream, cashier)
    await gw.call(acc, "r402_topup", {"request": "пополни"})
    (payment_id,) = yk.payments
    yk.pay(payment_id)
    ledger.credit_payment(payment_id, 10000)  # Ревизор зачислил раньше Кассира
    again = await gw.call(acc, "r402_topup", {"request": "ещё раз"})
    assert not again.is_error and again.structured == {
        "credited": True,
        "balance_kopecks": 10000,
    }
    assert len(yk.payments) == 1


async def test_every_retry_hint_names_the_tool(
    ledger, prices, upstream, yk, clock, acc
):
    cashier = make_cashier(ledger, yk, clock=clock)
    gw = make_gateway(ledger, prices, upstream, cashier)
    ledger.reserve_payment(acc, 10000)  # создание не завершено
    out = await gw.call(acc, "r402_topup", {"request": "пополни"})
    assert out.is_error and "повторите" in out.text and "r402_topup" in out.text
    yk.down = True
    other = ledger.create_account("h2")
    down = await gw.call(other, "r402_topup", {"request": "пополни"})
    assert "повторите" not in down.text or "r402_topup" in down.text


async def test_parallel_requests_one_payment(ledger, prices, upstream, yk, clock, acc):
    cashier = make_cashier(ledger, yk, clock=clock)
    gw = make_gateway(ledger, prices, upstream, cashier)
    results = await asyncio.gather(
        *(gw.call(acc, "r402_topup", {"request": str(i)}) for i in range(5))
    )
    assert len(yk.payments) == 1
    assert len({r.structured["payment_id"] for r in results if not r.is_error}) == 1
