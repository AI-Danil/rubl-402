from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fakes import FakeYooKassa
from pydantic import TypeAdapter

from rubl402 import yookassa
from rubl402.demo.yookassa_server import running_server
from rubl402.yookassa import (
    McpYooKassa,
    YooKassaBadReply,
    YooKassaError,
    YooKassaUnavailable,
)

TOKEN = "tok-test"


def since():
    return datetime.now(UTC) - timedelta(days=1)


async def test_all_five_tools_through_real_mcp(ledger):
    fake = FakeYooKassa()
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        created = await client.create_payment(30000)
        assert created.status == "pending" and created.amount == 30000
        assert created.confirmation_url == f"https://pay.test/{created.id}"
        got = await client.get_payment(created.id)
        assert got == created
        fake.pay(created.id)
        rid = fake.refund(created.id, 5000)
        assert (await client.get_refund(rid)).amount == 5000
        assert [p.status for p in await client.get_payments_list(since())] == [
            "succeeded"
        ]
        assert [
            p.id for p in await client.get_payments_list(since(), status="pending")
        ] == []
        assert [r.id for r in await client.get_refunds_list(since())] == [rid]
    tools = [c["tool"] for c in ledger.mcp_calls()]
    assert "create_payment" in tools and "get_refunds" in tools
    assert "get_payments" in tools and "get_payments_list" not in tools
    assert TOKEN not in str(ledger.mcp_calls())


async def test_two_pages_and_since_filter(ledger):
    fake = FakeYooKassa()
    for _ in range(130):
        await fake.create_payment(100)
    old = await fake.create_payment(100)
    fake.created_at[old.id] = datetime.now(UTC) - timedelta(days=4)
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        assert len(await client.get_payments_list(since())) == 130
        assert (
            len(await client.get_payments_list(datetime.now(UTC) - timedelta(days=10)))
            == 131
        )
    assert fake.calls["get_payments"] == 2 + 2


async def test_extra_argument_is_rejected_by_server(ledger):
    async with running_server(FakeYooKassa(), TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        with pytest.raises(YooKassaError):
            await client._call("get_payment", {"id": "p1", "lang": "ru"})
        with pytest.raises(YooKassaError):
            await client.get_payment("нет такого")


async def test_bounded_calendar_filters_both_lists(ledger):
    fake = FakeYooKassa()
    paid = []
    refunds = []
    now = datetime.now(UTC)
    for days in (8, 4, 1):
        item = await fake.create_payment(1000)
        fake.pay(item.id)
        rid = fake.refund(item.id, 1000)
        fake.created_at[item.id] = fake.created_at[rid] = now - timedelta(days=days)
        paid.append(item.id)
        refunds.append(rid)
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        start, end = now - timedelta(days=6), now - timedelta(days=2)
        assert [p.id for p in await client.get_payments_list(start, until=end)] == [
            paid[1]
        ]
        assert [r.id for r in await client.get_refunds_list(start, until=end)] == [
            refunds[1]
        ]


async def test_wrong_token_is_unavailable(ledger):
    async with running_server(FakeYooKassa(), TOKEN) as url:
        client = McpYooKassa(url, "tok-bad", ledger, "test")
        with pytest.raises(YooKassaUnavailable) as exc:
            await client.get_payment("p1")
        assert "tok-bad" not in str(exc.value)
    assert ledger.mcp_calls()[0]["ok"] is False and "tok-bad" not in str(
        ledger.mcp_calls()
    )


async def test_server_down_is_unavailable(ledger):
    async with running_server(FakeYooKassa(), TOKEN) as url:
        pass
    client = McpYooKassa(url, TOKEN, ledger, "test")
    with pytest.raises(YooKassaUnavailable):
        await client.get_payment("p1")


async def test_error_after_create_is_unknown_outcome_not_rejection(ledger):
    fake = FakeYooKassa()
    fake.lose_create_reply = True  # платёж создан, ответ ошибочный
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        with pytest.raises(YooKassaBadReply):
            await client.create_payment(10000)
    assert len(fake.payments) == 1  # внешний объект есть, повторять создание нельзя


async def test_client_has_explicit_timeout(ledger, monkeypatch):
    seen = []
    real = httpx2.AsyncClient

    class Spy(real):
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get("timeout"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(yookassa.httpx2, "AsyncClient", Spy)
    fake = FakeYooKassa()
    async with running_server(fake, TOKEN) as url:
        await McpYooKassa(url, TOKEN, ledger, "test").get_payments_list(since())
    assert seen == [httpx2.Timeout(yookassa.YOOKASSA_TIMEOUT_S)]


@pytest.mark.parametrize(
    "make", [lambda: RuntimeError("x"), lambda: _validation_error()]
)
async def test_any_sdk_exception_is_unavailable(ledger, monkeypatch, make):
    class Broken(yookassa.ClientSession):
        async def call_tool(self, *args, **kwargs):
            raise make()

    monkeypatch.setattr(yookassa, "ClientSession", Broken)
    async with running_server(FakeYooKassa(), TOKEN) as url:
        with pytest.raises(YooKassaUnavailable):
            await McpYooKassa(url, TOKEN, ledger, "test").get_payment("p1")


def _validation_error():
    try:
        TypeAdapter(int).validate_python("x")
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError


async def test_receipt_refusal_is_definite_and_typed(ledger):
    fake = FakeYooKassa()
    fake.receipt_required = True  # как тестовый магазин хакатона
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        with pytest.raises(yookassa.ReceiptRequired) as exc:
            await client.create_payment(10000)
    assert isinstance(exc.value, yookassa.CreateRejected)
    assert exc.value.code == "invalid_request" and exc.value.param == "receipt"
    assert fake.payments == {}  # отказ до создания: внешнего платежа нет


async def test_error_content_is_code_description_param(ledger):
    async with running_server(FakeYooKassa(), TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        with pytest.raises(yookassa.ToolError) as exc:
            await client.get_payment("2f000009-000f-5000-8000-1db1a0a0a0a0")
    assert exc.value.code == "not_found" and exc.value.param == "payment_id"
    assert exc.value.description


async def test_refunds_forbidden_is_typed(ledger):
    fake = FakeYooKassa()
    fake.refunds_forbidden = True
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        with pytest.raises(yookassa.YooKassaForbidden):
            await client.get_refunds_list(since())
    assert ledger.mcp_calls()[0]["ok"] is False


async def test_invoice_roundtrip_through_real_mcp(ledger):
    fake = FakeYooKassa()
    cart = [{"description": "300 ₽", "price": 30000, "quantity": 1}]
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        inv = await client.create_invoice(
            30000, "Пополнение", cart, datetime.now(UTC) + timedelta(days=7)
        )
        assert len(inv.id) == 39 and inv.id.startswith("in-")
        assert inv.status == "pending" and inv.payment_id is None
        assert inv.url and inv.url.startswith("https://")
        pid = fake.pay_invoice(inv.id)
        got = await client.get_invoice(inv.id)
        assert got.payment_id == pid and len(pid) == 36
        paid = await client.get_payment(pid)
        assert paid.status == "succeeded" and paid.amount == 30000
        with pytest.raises(YooKassaError):
            await client.get_invoice("in-неизвестный")
    assert inv.url not in str(ledger.mcp_calls())
    assert TOKEN not in str(ledger.mcp_calls())


async def test_server_rejects_unknown_tool_names(ledger):
    async with running_server(FakeYooKassa(), TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        with pytest.raises(YooKassaError):
            await client._call("get_payments_list", {})
        with pytest.raises(YooKassaError):
            # у живого create_payment аргумента description нет
            await client._call(
                "create_payment",
                {"amount": {"value": "1.00", "currency": "RUB"}, "description": "d"},
            )
