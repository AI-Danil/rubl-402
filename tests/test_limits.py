"""Пределы одновременных вызовов продавца (задача 7)."""

import asyncio

from helpers import make_cashier

from rubl402 import gateway as gateway_module
from rubl402.gateway import Gateway


async def settle_in_background(cond):
    for _ in range(100):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("условие не наступило")


async def test_concurrent_limit_answers_busy_without_charge(
    monkeypatch, gw, ledger, upstream, acc_with_10000
):
    monkeypatch.setattr(gateway_module, "MAX_CONCURRENT_PER_ACCOUNT", 2)
    upstream.release = asyncio.Event()
    running = [
        asyncio.create_task(gw.call(acc_with_10000, "search", {})) for _ in range(2)
    ]
    await settle_in_background(lambda: len(upstream.calls) == 2)
    busy = await gw.call(acc_with_10000, "search", {})
    assert busy.is_error and "занят" in busy.text and "search" in busy.text
    assert ledger.balance(acc_with_10000) == 10000 - 2 * 500  # третий не списан
    upstream.release.set()
    results = await asyncio.gather(*running)
    assert all(not r.is_error for r in results)
    assert ledger.balance(acc_with_10000) == 9000
    assert len(upstream.calls) == 2  # продавца третий вызов не беспокоил


async def test_slot_held_until_seller_call_ends_after_cancel(
    monkeypatch, gw, ledger, upstream, acc_with_10000
):
    monkeypatch.setattr(gateway_module, "MAX_CONCURRENT_PER_ACCOUNT", 1)
    upstream.release = asyncio.Event()
    first = asyncio.create_task(gw.call(acc_with_10000, "search", {}))
    await settle_in_background(lambda: len(upstream.calls) == 1)
    first.cancel()  # покупатель ушёл, а продавец ещё работает
    await asyncio.gather(first, return_exceptions=True)
    still_busy = await gw.call(acc_with_10000, "search", {})
    assert still_busy.is_error and "занят" in still_busy.text
    upstream.release.set()
    await settle_in_background(lambda: not gw._flights)
    again = await gw.call(acc_with_10000, "search", {})
    assert not again.is_error  # слот освободился по окончании вызова продавца
    assert ledger.balance(acc_with_10000) == 10000 - 2 * 500


async def test_free_slots_are_per_address_for_accounts_without_credit(
    monkeypatch, ledger, prices, upstream, stub_cashier
):
    monkeypatch.setattr(gateway_module, "MAX_CONCURRENT_FREE_PER_ADDRESS", 1)
    gw = Gateway(ledger, prices, upstream, stub_cashier)
    upstream.release = asyncio.Event()
    a, b = ledger.create_account("a"), ledger.create_account("b")
    first = asyncio.create_task(gw.call(a, "ping", {}, source="10.0.0.1"))
    await settle_in_background(lambda: len(upstream.calls) == 1)
    busy = await gw.call(b, "ping", {}, source="10.0.0.1")
    assert busy.is_error and "занят" in busy.text and "ping" in busy.text
    other = asyncio.create_task(gw.call(b, "ping", {}, source="10.0.0.2"))
    await settle_in_background(lambda: len(upstream.calls) == 2)
    upstream.release.set()
    assert not (await first).is_error and not (await other).is_error


async def test_paid_but_not_credited_buyer_passes_full_free_slots(
    monkeypatch, ledger, prices, upstream, yk, clock
):
    monkeypatch.setattr(gateway_module, "MAX_CONCURRENT_FREE_TOTAL", 1)
    cashier = make_cashier(ledger, yk, clock=clock)
    gw = Gateway(ledger, prices, upstream, cashier)
    stranger = ledger.create_account("посторонний")
    payer = ledger.create_account("оплативший")
    topup = await gw.call(
        payer, "r402_topup", {"request": "пополни"}, source="10.0.0.5"
    )
    upstream.release = asyncio.Event()
    hold = asyncio.create_task(gw.call(stranger, "ping", {}, source="10.0.0.6"))
    await settle_in_background(
        lambda: len(upstream.calls) == 1
    )  # свободные слоты заняты
    blocked = await gw.call(ledger.create_account("ещё"), "ping", {}, source="10.0.0.7")
    assert blocked.is_error and "занят" in blocked.text
    yk.pay(topup.structured["payment_id"])  # оплатил, но зачисления в базе ещё нет
    assert not ledger.has_credit(payer)
    task = asyncio.create_task(gw.call(payer, "search", {}, source="10.0.0.5"))
    await settle_in_background(lambda: len(upstream.calls) == 2)
    upstream.release.set()
    assert not (await task).is_error  # оплативший уходит из корзины без зачислений
    assert ledger.balance(payer) == 10000 - 500
    await hold


async def test_busy_after_charge_reverses_the_charge(
    monkeypatch, gw, ledger, upstream, acc_with_10000
):
    monkeypatch.setattr(gateway_module, "MAX_CONCURRENT_UPSTREAM", 0)
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error and "занят" in out.text
    assert ledger.balance(acc_with_10000) == 10000
    assert upstream.calls == []


async def test_failed_reversal_is_retried(gw, ledger, acc_with_10000, monkeypatch):
    real = ledger.reverse
    fail = {"on": True}

    def flaky(entry_id):
        if fail["on"]:
            raise RuntimeError("диск")
        return real(entry_id)

    monkeypatch.setattr(ledger, "reverse", flaky)
    gw._upstream.raise_next = RuntimeError("сбой продавца")
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error
    assert ledger.balance(acc_with_10000) == 9500  # отмена не удалась
    assert gw.retry_reversals() == 0  # диск ещё болен
    fail["on"] = False
    assert gw.retry_reversals() == 1
    assert ledger.balance(acc_with_10000) == 10000
    assert gw.retry_reversals() == 0  # повтор безопасен
