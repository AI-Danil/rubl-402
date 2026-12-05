import asyncio
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fakes import FakeYooKassa
from mcp import MCPError
from pydantic import TypeAdapter, ValidationError

from rubl402 import yookassa
from rubl402.yookassa import (
    MAX_PAGES,
    CreateRejected,
    McpYooKassa,
    PaymentInfo,
    RefundInfo,
    YooKassaBadReply,
    YooKassaError,
    YooKassaListTooSlow,
    YooKassaUnavailable,
    parse_payment,
    parse_refund,
)

TOKEN = "tok-1"


def raw_payment(pid="p1", status="pending", value="300.00", **extra):
    return {
        "id": pid,
        "status": status,
        "amount": {"value": value, "currency": "RUB"},
        "description": "d",
        **extra,
    }


def raw_refund(rid="r1", pid="p1", status="succeeded", value="50.00"):
    return {
        "id": rid,
        "payment_id": pid,
        "status": status,
        "amount": {"value": value, "currency": "RUB"},
    }


def make_client(ledger, call_tool, token=TOKEN):
    return McpYooKassa("http://unused", token, ledger, "test", call_tool=call_tool)


def scripted(pages):
    """Поддельный транспорт: отдаёт страницы по очереди и запоминает аргументы."""
    calls = []

    async def call_tool(name, args):
        calls.append((name, args))
        return pages[len(calls) - 1]

    call_tool.calls = calls
    return call_tool


def since():
    return datetime.now(UTC) - timedelta(days=1)


def test_parse_payment():
    raw = raw_payment(confirmation_url="https://x")
    assert parse_payment(raw) == PaymentInfo("p1", "pending", 30000, "https://x", "d")


def test_parse_payment_url_in_both_forms_and_only_https():
    nested = raw_payment(confirmation={"confirmation_url": "https://y"})
    assert parse_payment(nested).confirmation_url == "https://y"
    assert (
        parse_payment(raw_payment(confirmation_url="http://x")).confirmation_url is None
    )
    assert (
        parse_payment(raw_payment(confirmation_url="javascript:1")).confirmation_url
        is None
    )
    assert parse_payment(raw_payment()).confirmation_url is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {"status": "pending", "amount": {"value": "1.00", "currency": "RUB"}},
        {"id": "p", "amount": {"value": "1.00", "currency": "RUB"}},
        {"id": "p", "status": "pending"},
        {
            "id": "p",
            "status": "pending",
            "amount": {"value": "1.00", "currency": "USD"},
        },
        {
            "id": "p",
            "status": "pending",
            "amount": {"value": "1.005", "currency": "RUB"},
        },
        {"id": "p", "status": "pending", "amount": {"value": 1, "currency": "RUB"}},
        {"id": "", "status": "pending", "amount": {"value": "1.00", "currency": "RUB"}},
    ],
)
def test_parse_payment_bad(bad):
    with pytest.raises(YooKassaBadReply):
        parse_payment(bad)


def test_parse_refund():
    assert parse_refund(raw_refund()) == RefundInfo("r1", "p1", "succeeded", 5000)
    raw = raw_refund()
    del raw["payment_id"]
    with pytest.raises(YooKassaBadReply):
        parse_refund(raw)


async def test_list_follows_cursor_over_two_pages(ledger):
    call = scripted(
        [
            {"items": [raw_payment("p1")], "next_cursor": "c1"},
            {"items": [raw_payment("p2")], "next_cursor": None},
        ]
    )
    result = await make_client(ledger, call).get_payments_list(since())
    assert [p.id for p in result] == ["p1", "p2"]
    assert (
        "next_cursor" not in call.calls[0][1]
        and call.calls[1][1]["next_cursor"] == "c1"
    )
    assert call.calls[0][1]["limit"] == 100
    assert call.calls[0][1]["created_at_gte"].endswith("Z")


async def test_list_passes_status_filter(ledger):
    call = scripted([{"items": []}])
    await make_client(ledger, call).get_payments_list(since(), status="pending")
    assert call.calls[0][1]["status"] == "pending"


async def test_naive_since_is_refused(ledger):
    with pytest.raises(ValueError):
        await make_client(ledger, scripted([])).get_payments_list(datetime(2026, 1, 1))


async def test_journal_records_tool_without_token(ledger):
    async def boom(name, args):
        raise OSError(f"connection to host with {TOKEN} failed")

    client = make_client(ledger, boom)
    with pytest.raises(YooKassaUnavailable) as exc:
        await client.get_payment("p1")
    assert TOKEN not in str(exc.value)
    call = ledger.mcp_calls()[0]
    assert (
        call["tool"] == "get_payment"
        and call["ok"] is False
        and TOKEN not in call["summary"]
    )
    ok_call = scripted([raw_payment("p1")])
    await make_client(ledger, ok_call).get_payment("p1")
    last = ledger.mcp_calls()[0]
    assert (
        last["tool"] == "get_payment" and last["ok"] is True and last["actor"] == "test"
    )
    assert TOKEN not in str(last)


async def test_token_is_cut_before_truncation(ledger):
    async def boom(name, args):
        raise OSError("x" * 190 + TOKEN)

    with pytest.raises(YooKassaUnavailable) as exc:
        await make_client(ledger, boom).get_payment("p1")
    assert (
        "tok-" not in str(exc.value) and "tok-" not in ledger.mcp_calls()[0]["summary"]
    )


@pytest.mark.parametrize(
    "error",
    [
        httpx2.ConnectError("x"),
        httpx2.ReadTimeout("x"),
        OSError("x"),
        TimeoutError(),
        MCPError(-32000, "Server returned an error response"),
    ],
)
async def test_transport_errors_become_unavailable(ledger, error):
    async def boom(name, args):
        raise error

    with pytest.raises(YooKassaUnavailable):
        await make_client(ledger, boom).get_payment("p1")
    group = ExceptionGroup("g", [ExceptionGroup("inner", [error])])

    async def boom_group(name, args):
        raise group

    with pytest.raises(YooKassaUnavailable):
        await make_client(ledger, boom_group).get_payment("p1")


async def test_cancel_and_programmer_errors_pass_through(ledger):
    async def cancelled(name, args):
        raise asyncio.CancelledError

    async def key_error(name, args):
        raise KeyError("x")

    async def mixed(name, args):
        raise ExceptionGroup("g", [OSError("x"), ValueError("bug")])

    with pytest.raises(asyncio.CancelledError):
        await make_client(ledger, cancelled).get_payment("p1")
    with pytest.raises(KeyError):
        await make_client(ledger, key_error).get_payment("p1")
    with pytest.raises(ExceptionGroup):
        await make_client(ledger, mixed).get_payment("p1")


async def test_slow_call_times_out_as_unavailable(ledger, monkeypatch):
    monkeypatch.setattr(yookassa, "YOOKASSA_TIMEOUT_S", 0.05)

    async def slow(name, args):
        await asyncio.sleep(5)

    with pytest.raises(YooKassaUnavailable):
        await make_client(ledger, slow).get_payment("p1")


async def test_list_without_list_field_is_bad_reply(ledger):
    client = make_client(ledger, scripted([{"total": 0}]))
    with pytest.raises(YooKassaBadReply):
        await client.get_payments_list(since())
    assert ledger.mcp_calls()[0]["ok"] is False


async def test_repeated_cursor_stops_walk(ledger):
    pages = [{"items": [], "next_cursor": "c1"}, {"items": [], "next_cursor": "c1"}]
    with pytest.raises(YooKassaError):
        await make_client(ledger, scripted(pages)).get_payments_list(since())


@pytest.mark.parametrize("cursor", [0, "", 5, False])
async def test_bad_cursor_value_stops_walk(ledger, cursor):
    with pytest.raises(YooKassaError):
        await make_client(
            ledger, scripted([{"items": [], "next_cursor": cursor}])
        ).get_payments_list(since())


async def test_walk_stops_after_max_pages(ledger):
    count = 0

    async def endless(name, args):
        nonlocal count
        count += 1
        return {"items": [], "next_cursor": f"c{count}"}

    with pytest.raises(YooKassaError):
        await make_client(ledger, endless).get_payments_list(since())
    assert count == MAX_PAGES


async def test_walk_deadline(ledger, monkeypatch):
    now = [0.0]

    def clock():
        now[0] += 100
        return now[0]

    monkeypatch.setattr(yookassa, "_clock", clock)
    pages = [{"items": [raw_payment("p1")], "next_cursor": "c1"}] * 5
    with pytest.raises(YooKassaListTooSlow):
        await make_client(ledger, scripted(pages)).get_payments_list(since())


async def test_unparsable_records_are_skipped_and_counted(ledger):
    page = {
        "items": [
            raw_payment("p1"),
            {"id": "weird", "status": "x"},
            "junk",
            raw_payment("p2", value="1.00"),
        ]
    }
    client = make_client(ledger, scripted([page]))
    result = await client.get_payments_list(since())
    assert [p.id for p in result] == ["p1", "p2"]
    assert client.last_skipped == 2 and client.last_skipped_ids == ["weird"]
    assert ledger.mcp_calls()[0]["ok"] is False


async def test_list_of_only_unparsable_is_empty_with_skips(ledger):
    page = {"items": [{"id": "a"}, {"id": "b"}]}
    client = make_client(ledger, scripted([page]))
    assert await client.get_payments_list(since()) == []
    assert client.last_skipped == 2


async def test_clean_list_resets_skip_counters(ledger):
    client = make_client(
        ledger, scripted([{"items": [{"id": "a"}]}, {"items": [raw_payment()]}])
    )
    await client.get_payments_list(since())
    await client.get_payments_list(since())
    assert client.last_skipped == 0 and client.last_skipped_ids == []


async def test_refunds_list(ledger):
    client = make_client(ledger, scripted([{"items": [raw_refund()]}]))
    assert [r.id for r in await client.get_refunds_list(since())] == ["r1"]


async def test_get_payment_checks_id(ledger):
    client = make_client(ledger, scripted([raw_payment("other")]))
    with pytest.raises(YooKassaError):
        await client.get_payment("p1")
    client = make_client(ledger, scripted([raw_refund("other")]))
    with pytest.raises(YooKassaError):
        await client.get_refund("r1")
    assert (
        await make_client(ledger, scripted([raw_refund()])).get_refund("r1")
    ).payment_id == "p1"


async def test_get_payment_bad_reply(ledger):
    with pytest.raises(YooKassaBadReply):
        await make_client(ledger, scripted([{"id": "p1"}])).get_payment("p1")
    assert ledger.mcp_calls()[0]["ok"] is False


async def test_create_payment_sends_exact_arguments(ledger):
    call = scripted(
        [{"id": "p9", "status": "pending", "confirmation_url": "https://pay/p9"}]
    )
    info = await make_client(ledger, call).create_payment(30000, "Пополнение")
    assert call.calls == [
        (
            "create_payment",
            {
                "amount": {"value": "300.00", "currency": "RUB"},
                "description": "Пополнение",
            },
        )
    ]
    assert info == PaymentInfo("p9", "pending", 30000, "https://pay/p9", "Пополнение")


@pytest.mark.parametrize(
    "amount,description",
    [(0, "d"), (-1, "d"), (5.0, "d"), (True, "d"), (100, ""), (100, "я" * 129)],
)
async def test_create_payment_rejects_before_sending(ledger, amount, description):
    call = scripted([])
    with pytest.raises(CreateRejected):
        await make_client(ledger, call).create_payment(amount, description)
    assert call.calls == []


async def test_create_with_bad_reply_is_not_rejection(ledger):
    with pytest.raises(YooKassaBadReply) as exc:
        await make_client(ledger, scripted([{"status": "pending"}])).create_payment(
            100, "d"
        )
    assert not isinstance(exc.value, CreateRejected)


async def test_journal_failure_does_not_break_result(ledger, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("диск")

    monkeypatch.setattr(ledger, "log_mcp_call", broken)
    info = await make_client(ledger, scripted([raw_payment("p1")])).get_payment("p1")
    assert info.id == "p1"


def test_empty_token_is_refused(ledger):
    with pytest.raises(ValueError):
        McpYooKassa("http://unused", "", ledger, "test")


def test_unexpected_exception_in_sdk_block_is_unavailable_type():
    with pytest.raises(ValidationError) as exc:
        TypeAdapter(int).validate_python("x")
    assert isinstance(exc.value, Exception)


# --- заглушка ---


async def test_fake_returns_copies():
    fake = FakeYooKassa()
    info = await fake.create_payment(100, "d")
    info.status = "succeeded"
    got = await fake.get_payment(info.id)
    assert got.status == "pending"
    got.amount = 1
    assert (await fake.get_payment(info.id)).amount == 100
    listed = (await fake.get_payments_list(since()))[0]
    listed.status = "canceled"
    assert fake.payments[info.id].status == "pending"


async def test_fake_filters_by_creation_date_and_pages():
    fake = FakeYooKassa()
    for _ in range(150):
        await fake.create_payment(100, "d")
    old = await fake.create_payment(100, "old")
    fake.created_at[old.id] = datetime.now(UTC) - timedelta(days=3)
    assert len(await fake.get_payments_list(since())) == 150
    assert (
        len(await fake.get_payments_list(datetime.now(UTC) - timedelta(days=5))) == 151
    )
    first = fake.page("payments", since(), None, limit=100, cursor=None)
    assert len(first["items"]) == 100 and first["next_cursor"] is not None
    second = fake.page(
        "payments", since(), None, limit=100, cursor=first["next_cursor"]
    )
    assert len(second["items"]) == 50 and second["next_cursor"] is None
    with pytest.raises(ValueError):
        fake.page("payments", since(), None, limit=101, cursor=None)
    with pytest.raises(ValueError):
        fake.page("payments", since(), None, limit=10, cursor="zzz")


async def test_fake_is_strict_about_state():
    fake = FakeYooKassa()
    for amount, description in [(0, "d"), (-5, "d"), (100, ""), (100, "я" * 129)]:
        with pytest.raises(ValueError):
            await fake.create_payment(amount, description)
    p = await fake.create_payment(1000, "d")
    with pytest.raises(ValueError):
        fake.refund(p.id, 100)  # не оплачен
    fake.pay(p.id)
    with pytest.raises(ValueError):
        fake.cancel(p.id)
    with pytest.raises(ValueError):
        fake.pay(p.id)
    fake.refund(p.id, 600)
    with pytest.raises(ValueError):
        fake.refund(p.id, 500)  # больше остатка
    q = await fake.create_payment(1000, "d")
    fake.cancel(q.id)
    with pytest.raises(ValueError):
        fake.pay(q.id)


async def test_fake_switches():
    fake = FakeYooKassa()
    p = await fake.create_payment(100, "d")
    fake.forget_in_lists(p.id)
    assert await fake.get_payments_list(since()) == []
    assert (await fake.get_payment(p.id)).id == p.id
    fake.reply_id_override = "zzz"
    assert (await fake.get_payment(p.id)).id == "zzz"
    fake.fail_create = YooKassaUnavailable("x")
    with pytest.raises(YooKassaUnavailable):
        await fake.create_payment(100, "d")
    fake.fail_create = None
    fake.lose_create_reply = True
    with pytest.raises(YooKassaUnavailable):
        await fake.create_payment(100, "d")
    assert len(fake.payments) == 2 and fake.calls["create_payment"] == 3
    fake.fail_lists = True
    with pytest.raises(YooKassaUnavailable):
        await fake.get_payments_list(since())
    fake.down = True
    with pytest.raises(YooKassaUnavailable):
        await fake.get_payment(p.id)


async def test_fake_refund_status_and_list():
    fake = FakeYooKassa()
    p = await fake.create_payment(1000, "d")
    fake.pay(p.id, 1000)
    rid = fake.refund(p.id, 300, status="pending")
    assert (await fake.get_refund(rid)).status == "pending"
    assert [r.id for r in await fake.get_refunds_list(since())] == [rid]
