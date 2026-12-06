"""Отдельный выбор счёта делит денежные гарантии с основным пополнением."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeLLM
from helpers import make_cashier, make_settings

from rubl402.app import build_app
from rubl402.auditor import Auditor
from rubl402.cashier import TopupUnavailable
from rubl402.demo.yookassa_server import running_server
from rubl402.guard import GuardError
from rubl402.yookassa import McpYooKassa, YooKassaBadReply


@pytest.mark.parametrize("enabled", [False, True])
async def test_invoice_tool_from_settings_only_in_topup(
    enabled, tmp_path, yk, upstream
):
    name = "create_invoice_topup" if enabled else "create_topup"
    llm = FakeLLM([("call", name, {"package_id": "p300"}), ("say", "готово")])
    app = build_app(
        make_settings(tmp_path, invoices_enabled=enabled),
        yookassa=yk,
        upstream=upstream,
        llm=llm,
    )
    async with app.router.lifespan_context(app):
        c = app.state.cashier
        account = app.state.ledger.create_account("h")
        result = await c.topup(account, "Выстави счёт")
        assert ("create_invoice_topup" in llm.tool_names[0]) is enabled
        assert ("create_topup" in llm.tool_names[0]) and result.amount == 30000
        assert (result.payment_id in yk.invoices) is enabled
        await c.support(account, "Что с оплатой?")
        assert {"create_invoice_topup", "create_topup"}.isdisjoint(llm.tool_names[-1])


async def test_direct_invoice_disabled_does_not_consume_quota(ledger, yk, acc):
    c = make_cashier(ledger, yk)
    with pytest.raises(GuardError):
        await c.create_invoice_topup(acc, "p100")
    assert not yk.calls and ledger.open_payment(acc) is None
    assert (await c.create_topup(acc, "p100")).payment_id in yk.payments


async def test_invoice_mode_keeps_existing_model_choice_with_flag_off(ledger, yk, acc):
    llm = FakeLLM([("call", "create_topup", {"package_id": "p300"})])
    c = make_cashier(ledger, yk, llm, topup_mode="invoice", invoices_enabled=False)
    result = await c.topup(acc, "пополни")
    assert "create_invoice_topup" not in llm.tool_names[0]
    assert result.payment_id in yk.invoices and not yk.payments


async def test_both_model_tools_share_one_creation(ledger, yk, acc):
    llm = FakeLLM(
        [
            ("call", "create_invoice_topup", {"package_id": "p100"}),
            ("call", "create_topup", {"package_id": "p300"}),
        ]
    )
    c = make_cashier(ledger, yk, llm, invoices_enabled=True)
    at = datetime.now(UTC)
    result = await c.topup(acc, "счёт")
    assert result.payment_id in yk.invoices and result.amount == 10000
    assert len(yk.invoice_requests) == 1 and not yk.payments
    req = yk.invoice_requests[0]
    assert req["cart"] == [
        {"description": c._prices.package("p100").title, "price": 10000, "quantity": 1}
    ]
    assert (
        at + timedelta(days=7)
        <= req["expires_at"]
        <= datetime.now(UTC) + timedelta(days=7)
    )
    assert "Платёж уже создан" in llm.transcript


async def test_invoice_and_payment_share_source_limit(ledger, yk):
    c = make_cashier(ledger, yk, invoices_enabled=True)
    for i, method in enumerate(
        [c.create_topup, c.create_invoice_topup, c.create_topup]
    ):
        await method(ledger.create_account(str(i)), "p100", source="127.0.0.1")
    with pytest.raises(TopupUnavailable):
        await c.create_invoice_topup(
            ledger.create_account("last"), "p100", source="127.0.0.1"
        )
    assert len(yk.payments) == 2 and len(yk.invoices) == 1


async def test_unparsed_explicit_invoice_holds_the_reservation(ledger, yk, acc):
    c = make_cashier(ledger, yk, invoices_enabled=True)
    yk.fail_create = YooKassaBadReply("ответ повреждён")
    with pytest.raises(YooKassaBadReply):
        await c.create_invoice_topup(acc, "p100")
    yk.fail_create = None
    with pytest.raises(GuardError):
        await c.create_topup(acc, "p300")
    row = ledger.open_payment(acc)
    assert (row.kind, row.status) == ("invoice", "creating")
    assert yk.calls == {"create_invoice": 1}


async def test_credit_and_refund_after_disabling_invoice_tool(
    ledger, yk, acc, prices, notifier
):
    c = make_cashier(ledger, yk, invoices_enabled=True)
    result = await c.create_invoice_topup(acc, "p100")
    pid = yk.pay_invoice(result.payment_id)
    disabled = make_cashier(ledger, yk)
    auditor = Auditor(None, yk, ledger, prices, notifier)
    await asyncio.gather(auditor.reconcile(), disabled.settle_pending(acc))
    assert ledger.balance(acc) == 10000 and ledger.payment(pid).account_id == acc
    rid = yk.refund(pid, 10000)
    await auditor.reconcile()
    assert ledger.refund_known(rid) and ledger.balance(acc) == 0
    assert ledger.apply_refund("extra", pid, 1).reason == "over_credited"


async def test_mcp_invoice_without_amount_and_ordinary_payment_in_one_shop(
    ledger, yk, acc, prices, notifier, monkeypatch
):
    raw_invoice = yk._raw_invoice

    def omit_amount(iid):
        payload = raw_invoice(iid)
        payload.pop("amount", None)
        return payload

    monkeypatch.setattr(yk, "_raw_invoice", omit_amount)
    async with running_server(yk, "tok-1") as url:
        provider = McpYooKassa(url, "tok-1", ledger, "test")
        c = make_cashier(ledger, provider, invoices_enabled=True)
        other = ledger.create_account("other")
        direct = await c.create_topup(other, "p100")
        invoice = await c.create_invoice_topup(acc, "p300")
        assert ledger.payment(invoice.payment_id).amount == 30000
        yk.pay(direct.payment_id)
        pid = yk.pay_invoice(invoice.payment_id)
        returned = yk.refund(pid, 12000)
        report = await Auditor(None, provider, ledger, prices, notifier).reconcile()
        assert len(report.credited) == 2 and report.refunded == [returned]
        assert ledger.balance(other) == 10000 and ledger.balance(acc) == 18000
        assert {r["tool"] for r in ledger.mcp_calls()} == {
            "create_invoice",
            "get_invoice",
            "create_payment",
            "get_payment",
            "get_payments",
            "get_refunds",
            "get_refund",
        }
