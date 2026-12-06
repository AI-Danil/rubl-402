import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

from fakes import FailingLLM, FakeLLM
from helpers import age_deferred, age_payment, days_ago, make_cashier, register_payment

from rubl402.auditor import REFUND_MAX_ATTEMPTS, Auditor
from rubl402.cashier import own_prefix
from rubl402.yookassa import YooKassaUnavailable


async def test_bad_reply_for_unknown_payment_keeps_refund(auditor, yk, ledger, acc):
    from rubl402.yookassa import YooKassaBadReply

    pid = "later-linked"
    yk.add_payment(pid, "succeeded", 1500, "Заказ")
    rid = yk.refund(pid, 1500)
    yk.raise_on_get_payment[pid] = YooKassaBadReply("не удалось прочитать платёж")
    report = await auditor.reconcile()
    assert report.failed and [item["key"] for item in ledger.deferred("refund")] == [
        rid
    ]
    yk.raise_on_get_payment.clear()
    register_payment(ledger, acc, pid, 1500, "url")
    report = await auditor.reconcile()
    assert report.refunded == [rid] and ledger.balance(acc) == 0
    assert not ledger.deferred("refund") and ledger.refund_known(rid)


async def test_nine_day_outage_walks_old_interval_before_recent(
    yk, ledger, prices, notifier, cashier, acc
):
    from rubl402.auditor import MAX_WINDOW, utcnow

    now = utcnow()
    t = await cashier.create_topup(acc, "p100")
    yk.pay(t.payment_id)
    await cashier.settle_pending(acc)
    rid = yk.refund(t.payment_id, 3000)
    yk.age_refund(rid, days=8)
    old = now - timedelta(days=9)
    for name in ("payments", "refunds"):
        ledger.set_mark(name, old)
    for _ in range(2):
        audit = Auditor(None, yk, ledger, prices, notifier, now=lambda: now)
        await audit.reconcile()
        if _ == 0:
            assert old < ledger.get_mark("refunds") <= old + MAX_WINDOW
    assert ledger.refund_known(rid) and ledger.balance(acc) == 7000
    assert ledger.get_mark("refunds") == now


async def test_unparsed_payments_visible_and_retried_outside_live_window(
    auditor, yk, ledger, monkeypatch
):
    from rubl402.auditor import utcnow

    now = utcnow()
    old = now - timedelta(days=8)
    ledger.set_mark("payments", old)
    recovered = old + timedelta(hours=8)
    yk.add_payment(
        "unparsed", "succeeded", 500, own_prefix(ledger.gateway_tag()) + " пополнение"
    )
    yk.created_at["unparsed"] = recovered
    original = yk.get_payments_list
    broken = True
    calls = []

    async def listing(since, status=None, *, until=None):
        calls.append((since, until))
        items = (
            await original(since, status=status, until=until)
            if until is not None
            else await original(since, status=status)
        )
        if broken and any(p.id == "unparsed" for p in items):
            yk.last_skipped = 1
            yk.last_skipped_ids = []
            return [p for p in items if p.id != "unparsed"]
        return items

    monkeypatch.setattr(yk, "get_payments_list", listing)
    report = await auditor.reconcile()
    assert any(
        "платеж" in p.lower() and "не разобран" in p.lower() for p in report.problems
    )
    broken = False
    discovered = []
    for _ in range(12):
        before = len(calls)
        discovered.extend((await auditor.reconcile()).unknown)
        assert len(calls) - before <= 2
    assert discovered == ["unparsed"] and ledger.get_mark("payments") > now - timedelta(
        minutes=1
    )


async def test_background_audit_recovers_after_failed_iteration(
    tmp_path, yk, upstream, notifier, monkeypatch
):
    from helpers import make_settings

    from rubl402.app import build_app

    app = build_app(
        make_settings(tmp_path, audit_interval_seconds=0.01),
        yookassa=yk,
        upstream=upstream,
        notifier=notifier,
    )
    a = app.state.auditor
    reached = asyncio.Event()
    daily = a.daily_report
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("проверка")
        reached.set()

    monkeypatch.setattr(a, "run_once", flaky)
    monkeypatch.setattr(a, "daily_report", AsyncMock(wraps=daily))
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(reached.wait(), 2)
        assert any(e["kind"] == "auditor_crashed" for e in a.ledger.events())
        assert a.daily_report.await_count >= 1
        assert any("Суточный отчёт" in message for message in notifier.messages)


async def test_wrong_invoice_response_never_claims_another_payment(
    auditor, ledger, yk, acc, monkeypatch
):
    cashier = make_cashier(ledger, yk, topup_mode="invoice")
    invoice = await cashier.create_topup(acc, "p300")
    pid = yk.pay_invoice(invoice.payment_id)
    incorrect = await yk.get_invoice(invoice.payment_id)
    incorrect.id = "чужой-счёт"
    monkeypatch.setattr(yk, "get_invoice", AsyncMock(return_value=incorrect))
    report = await auditor.reconcile()
    assert report.problems and ledger.balance(acc) == 0 and ledger.payment(pid) is None


async def test_stuck_payment_is_quarantined_until_daily_retry(
    auditor, ledger, yk, acc, cashier
):
    topup = await cashier.create_topup(acc, "p100")
    yk.pay(topup.payment_id)
    yk.raise_on_get_payment[topup.payment_id] = RuntimeError("сломанная запись")
    for _ in range(REFUND_MAX_ATTEMPTS):
        report = await auditor.reconcile()
    assert report.problems
    calls = yk.calls["get_payment"]
    assert (await auditor.reconcile()).empty() and yk.calls["get_payment"] == calls
    auditor.now = lambda: days_ago(-2)
    yk.raise_on_get_payment.clear()
    assert (await auditor.reconcile()).credited == [topup.payment_id]
    assert ledger.balance(acc) == 10000


async def test_retry_approval_delivery_survives_restart(
    yk, ledger, prices, notifier, cashier, acc
):
    topup = await cashier.create_topup(acc, "p100")
    yk.pay(topup.payment_id)
    notifier.fail = True
    llm = FakeLLM(
        [
            (
                "call",
                "grant_compensation",
                {"account_label": "С1", "amount": 50000, "reason": "сбой"},
            )
        ]
    )
    await Auditor(llm, yk, ledger, prices, notifier).run_once()
    assert len(ledger.unsent_notices()) == 2 and ledger.balance(acc) == 10000
    notifier.fail = False
    await Auditor(None, yk, ledger, prices, notifier).run_once()
    assert (
        len(notifier.approvals) == len(notifier.messages) == 1
        and not ledger.unsent_notices()
    )


async def test_other_gateway_on_same_shop_is_foreign_sale(
    auditor, yk, ledger, cashier, acc
):
    own = await cashier.create_topup(acc, "p300")
    yk.add_payment(
        "other", "succeeded", 30000, "Рубль-402 other123: пополнение #1, Демо"
    )
    yk.refund("other", 30000)
    report = await auditor.reconcile()
    assert report.empty() and ledger.payment(own.payment_id).status == "pending"
    assert ledger.balance(acc) == 0 and not ledger.deferred("refund")


async def test_refund_check_failures_never_drop_refund(
    auditor, cashier, yk, ledger, acc
):
    topup = await cashier.create_topup(acc, "p100")
    yk.pay(topup.payment_id)
    rid = yk.refund(topup.payment_id, 10000)
    yk.fail_get_refund.add(rid)
    for _ in range(REFUND_MAX_ATTEMPTS):
        await auditor.reconcile()
    calls = yk.calls["get_refund"]
    assert calls == REFUND_MAX_ATTEMPTS
    await auditor.reconcile()
    assert yk.calls["get_refund"] == calls
    age_deferred(ledger, "refund", rid, days=1)
    yk.fail_get_refund.clear()
    await auditor.reconcile()
    assert ledger.balance(acc) == 0 and ledger.refund_known(rid)


async def test_overpaid_payment_is_left_to_owner(
    auditor, cashier, yk, ledger, notifier, acc
):
    topup = await cashier.create_topup(acc, "p300")
    yk.pay(topup.payment_id, 60000)
    await auditor.run_once()
    assert ledger.balance(acc) == 0
    assert "решает владелец" in notifier.messages[0]


async def test_forbidden_is_a_finding_and_payment_still_settles(
    auditor, cashier, yk, ledger, acc
):
    yk.refunds_forbidden = True
    topup = await cashier.create_topup(acc, "p100")
    yk.pay(topup.payment_id)
    report = await auditor.reconcile()
    assert not report.failed and not report.unavailable()
    assert report.credited == [topup.payment_id] and ledger.balance(acc) == 10000
    assert any("недоступны" in line for line in report.problems)
    assert (await auditor.reconcile()).empty()


async def test_refund_before_invoice_link_waits_then_applies(
    auditor, yk, ledger, acc, monkeypatch
):
    cashier = make_cashier(ledger, yk, topup_mode="invoice")
    invoice = await cashier.create_topup(acc, "p300")
    pid = yk.pay_invoice(invoice.payment_id)
    rid = yk.refund(pid, 30000)
    with monkeypatch.context() as patch:
        get = AsyncMock(side_effect=YooKassaUnavailable("сбой"))
        patch.setattr(yk, "get_invoice", get)
        report = await auditor.reconcile()
        assert report.failed and not report.unknown and get.await_count == 1
    assert not ledger.refund_known(rid) and ledger.balance(acc) == 0
    report = await auditor.reconcile()
    assert report.credited and report.refunded == [rid] and ledger.balance(acc) == 0


async def test_shop_refund_is_not_held_by_open_invoice(auditor, yk, ledger, acc):
    cashier = make_cashier(ledger, yk, topup_mode="invoice")
    await cashier.create_topup(acc, "p300")
    yk.add_payment("shop", "succeeded", 5000, "Заказ")
    yk.refund("shop", 5000)
    assert (await auditor.reconcile()).empty()
    assert ledger.deferred("refund") == [] and yk.calls["get_invoice"] == 1


async def test_outage_survives_restart_and_daily_delivery(yk, ledger, prices, notifier):
    now = days_ago(0)
    wall = lambda: now
    a = Auditor(None, yk, ledger, prices, notifier, now=wall)
    yk.down = True
    assert await a.run_once() == "unavailable" and not notifier.messages
    now += timedelta(minutes=31)
    a = Auditor(None, yk, ledger, prices, notifier, now=wall)
    assert await a.run_once() == "unavailable"
    await a.run_once()
    assert len(notifier.messages) == 1 and "30 минут" in notifier.messages[0]
    assert a.daily_due() and await a.daily_report() == "reported"
    assert not a.daily_due() and await a.daily_report() == "quiet"
    now += timedelta(days=1)
    assert a.daily_due()


async def test_credits_payment_of_silent_buyer(
    auditor, cashier, yk, ledger, acc
):  # Review Focus 2
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    report = await auditor.reconcile()
    assert report.credited == [t.payment_id] and ledger.balance(acc) == 30000


async def test_payment_paid_during_long_downtime_is_credited(
    auditor, cashier, yk, ledger, acc
):  # Review Focus 11
    await auditor.run_once()  # отметки стоят до простоя
    t = await cashier.create_topup(acc, "p300")
    age_payment(ledger, t.payment_id, days=3)
    yk.age_payment(t.payment_id, days=3)  # вне окна любого списка
    yk.pay(t.payment_id)
    yk.fail_lists = True  # списки недоступны, get_payment работает
    await auditor.run_once()
    assert ledger.balance(acc) == 30000


async def test_paid_payment_from_list_is_credited_before_the_queue(
    auditor, cashier, yk, ledger, acc
):
    for i in range(120):  # брошенные платежи постороннего
        register_payment(ledger, ledger.create_account(f"x{i}"), f"dead{i}", 10000, "u")
        yk.add_payment(
            f"dead{i}",
            "pending",
            10000,
            f"{own_prefix(ledger.gateway_tag())} пополнение #{i + 1}, Демо",
        )
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    await auditor.run_once()  # один запуск, очередь — 50 за запуск
    assert ledger.balance(acc) == 30000


async def test_gateway_never_closes_payment_itself(auditor, cashier, yk, ledger, acc):
    t = await cashier.create_topup(acc, "p300")
    age_payment(ledger, t.payment_id, days=60)
    yk.age_payment(t.payment_id, days=60)
    await auditor.run_once()
    assert ledger.payment(t.payment_id).status == "pending"


async def test_one_broken_row_does_not_stop_the_queue(
    auditor, cashier, yk, ledger, acc
):
    acc2 = ledger.create_account("h2")
    bad = await cashier.create_topup(acc, "p300")
    good = await cashier.create_topup(acc2, "p300")
    yk.raise_on_get_payment = {bad.payment_id: RuntimeError("сломанная запись")}
    yk.pay(good.payment_id)
    await auditor.run_once()
    await auditor.run_once()
    await auditor.run_once()
    assert ledger.balance(acc2) == 30000  # сломанная строка не мешает соседней


async def test_refund_debits_balance_and_notifies(
    auditor, cashier, yk, ledger, notifier, acc
):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    await cashier.settle_pending(acc)
    yk.refund(t.payment_id, 30000)
    await auditor.run_once()
    assert ledger.balance(acc) == 0 and len(notifier.messages) == 1


async def test_old_refund_after_lists_outage_is_debited(
    ledger, yk, prices, notifier, cashier, acc
):  # Review Focus 15
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    await cashier.settle_pending(acc)
    a = Auditor(None, yk, ledger, prices, notifier)
    await a.run_once()  # отметки поставлены
    rid = yk.refund(t.payment_id, 30000)
    yk.age_refund(rid, days=2)
    for name in ("payments", "refunds"):
        ledger.set_mark(name, days_ago(3))  # сверка не читала списки трое суток
    await a.run_once()
    assert ledger.balance(acc) == 0 and ledger.refund_known(rid)


async def test_refund_before_credit_is_applied_later(
    auditor, cashier, yk, ledger, acc
):  # Review Focus 12 и 22
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    yk.raise_on_get_payment = {
        t.payment_id: YooKassaUnavailable("нет связи")
    }  # платёж пока не зачислить
    rid = yk.refund(t.payment_id, 30000)
    await auditor.run_once()
    assert ledger.balance(acc) == 0 and not ledger.refund_known(
        rid
    )  # отложен, не отвергнут
    yk.raise_on_get_payment = {}
    await auditor.run_once()  # платёж зачислен и возврат списан в одном запуске
    assert ledger.balance(acc) == 0 and ledger.refund_known(rid)


async def test_refund_naming_another_payment_is_rejected(
    auditor, cashier, yk, ledger, acc
):
    acc2 = ledger.create_account("h2")
    a = await cashier.create_topup(acc, "p300")
    b = await cashier.create_topup(acc2, "p300")
    for t in (a, b):
        yk.pay(t.payment_id)
    await auditor.run_once()
    rid = yk.refund(a.payment_id, 30000)
    yk.get_refund_payment_override = {rid: b.payment_id}
    report = await auditor.reconcile()
    assert (
        ledger.balance(acc) == 30000
        and ledger.balance(acc2) == 30000
        and len(report.problems) == 1
    )


async def test_confirmed_refund_waits_for_credit_without_deadline(
    auditor, cashier, yk, ledger, acc
):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    yk.raise_on_get_payment = {t.payment_id: YooKassaUnavailable("нет связи")}
    rid = yk.refund(t.payment_id, 30000)
    await auditor.run_once()
    age_deferred(ledger, "refund", rid, days=10)  # ждёт дольше любого срока
    yk.raise_on_get_payment = {}
    await auditor.run_once()
    assert ledger.balance(acc) == 0 and ledger.refund_known(rid)  # и зачислен, и списан


async def test_unparsed_refunds_list_is_reported(auditor, yk, notifier):
    yk.last_skipped = 3
    yk.refunds_list_override = []  # все записи списка возвратов не разобрались
    assert await auditor.run_once() == "failed"
    assert any("не разобран" in m for m in notifier.messages)


async def test_stuck_refund_does_not_block_others(auditor, cashier, yk, ledger, acc):
    t = await cashier.create_topup(acc, "p1000")
    yk.pay(t.payment_id)
    await cashier.settle_pending(acc)
    stuck = yk.refund(t.payment_id, 10000)
    ok = yk.refund(t.payment_id, 20000)
    yk.fail_get_refund = {stuck}
    await auditor.run_once()
    assert (
        ledger.refund_known(ok)
        and not ledger.refund_known(stuck)
        and ledger.balance(acc) == 80000
    )


async def test_quiet_run_does_not_call_llm(ledger, yk, prices, notifier):
    llm = FakeLLM([])  # любой вызов модели в пустом сценарии — ошибка теста
    assert await Auditor(llm, yk, ledger, prices, notifier).run_once() == "quiet"
    assert llm.runs == 0 and notifier.messages == []


async def test_foreign_sale_is_ignored(ledger, yk, prices, notifier):  # Review Focus 10
    yk.add_payment(
        "zzz", "succeeded", 5000, "Заказ 16, Петров П. П.", currency="USD"
    )  # чужая продажа, да ещё в долларах
    llm = FakeLLM([])
    a = Auditor(llm, yk, ledger, prices, notifier)
    assert await a.run_once() == "quiet" and await a.run_once() == "quiet"
    assert llm.runs == 0 and ledger.unsent_notices() == [] and notifier.messages == []


async def test_own_payment_missing_in_journal_is_reported_once_not_credited(
    auditor, yk, ledger, acc
):
    yk.add_payment(
        "zzz",
        "succeeded",
        30000,
        f"{own_prefix(ledger.gateway_tag())} пополнение #1, Демо",
    )
    assert (await auditor.reconcile()).unknown == ["zzz"]
    assert (await auditor.reconcile()).unknown == [] and ledger.balance(acc) == 0


async def test_model_never_sees_identifiers(ledger, yk, prices, notifier, cashier, acc):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    llm = FakeLLM([("call", "get_report", {}), ("say", "ok")])
    await Auditor(llm, yk, ledger, prices, notifier).run_once()
    assert t.payment_id not in llm.transcript and f"счёт {acc}" not in llm.transcript
    assert (
        t.payment_id in notifier.messages[0]
    )  # владельцу настоящий идентификатор дописал код


async def test_big_compensation_needs_approval(
    ledger, yk, prices, notifier, cashier, acc
):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)  # событие: без него модель не вызывается
    llm = FakeLLM(
        [
            (
                "call",
                "grant_compensation",
                {"account_label": "С1", "amount": 50000, "reason": "сбой"},
            ),
            ("say", "ok"),
        ]
    )
    await Auditor(llm, yk, ledger, prices, notifier).run_once()
    assert ledger.balance(acc) == 30000 and len(notifier.approvals) == 1


async def test_daily_compensation_cap_is_shared(
    ledger, yk, prices, notifier, cashier, acc
):
    acc2 = ledger.create_account("h2")
    for a in (acc, acc2):
        t = await cashier.create_topup(a, "p100")
        yk.pay(t.payment_id)
    llm = FakeLLM(
        [
            (
                "call",
                "grant_compensation",
                {"account_label": "С1", "amount": 10000, "reason": "сбой"},
            ),
            (
                "call",
                "grant_compensation",
                {"account_label": "С2", "amount": 10000, "reason": "сбой"},
            ),
            ("say", "ok"),
        ]
    )
    await Auditor(llm, yk, ledger, prices, notifier).run_once()
    assert sorted([ledger.balance(acc), ledger.balance(acc2)]) == [
        10000,
        20000,
    ]  # порог 10000 общий на сутки
    assert len(notifier.approvals) == 1


async def test_llm_down_still_reconciles(ledger, yk, prices, notifier, cashier, acc):
    t = await cashier.create_topup(acc, "p300")
    yk.pay(t.payment_id)
    await Auditor(FailingLLM(), yk, ledger, prices, notifier).run_once()
    assert (
        ledger.balance(acc) == 30000 and len(notifier.messages) == 1
    )  # сводка от кода


async def test_three_failed_runs_give_one_owner_notice(
    auditor, cashier, yk, ledger, notifier, acc
):
    t = await cashier.create_topup(acc, "p300")
    yk.raise_on_get_payment = {t.payment_id: RuntimeError("сломанная запись")}
    for _ in range(5):
        await auditor.run_once()
    assert sum("сверка не проходит" in m for m in notifier.messages) == 1
