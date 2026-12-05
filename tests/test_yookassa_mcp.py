from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fake_yookassa_server import running_server
from fakes import FakeYooKassa
from pydantic import TypeAdapter

from rubl402 import yookassa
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
        created = await client.create_payment(30000, "Пополнение")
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
    assert "create_payment" in tools and "get_refunds_list" in tools
    assert TOKEN not in str(ledger.mcp_calls())


async def test_two_pages_and_since_filter(ledger):
    fake = FakeYooKassa()
    for _ in range(130):
        await fake.create_payment(100, "d")
    old = await fake.create_payment(100, "старый")
    fake.created_at[old.id] = datetime.now(UTC) - timedelta(days=4)
    async with running_server(fake, TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        assert len(await client.get_payments_list(since())) == 130
        assert (
            len(await client.get_payments_list(datetime.now(UTC) - timedelta(days=10)))
            == 131
        )
    assert fake.calls["get_payments_list"] == 2 + 2


async def test_extra_argument_is_rejected_by_server(ledger):
    async with running_server(FakeYooKassa(), TOKEN) as url:
        client = McpYooKassa(url, TOKEN, ledger, "test")
        with pytest.raises(YooKassaError):
            await client._call("get_payment", {"id": "p1", "lang": "ru"})
        with pytest.raises(YooKassaError):
            await client.get_payment("нет такого")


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
            await client.create_payment(10000, "d")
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
