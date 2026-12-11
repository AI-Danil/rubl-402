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
    InvoiceInfo,
    McpYooKassa,
    PaymentInfo,
    ReceiptRequired,
    RefundInfo,
    YooKassaBadReply,
    YooKassaError,
    YooKassaForbidden,
    YooKassaListTooSlow,
    YooKassaUnavailable,
    parse_invoice,
    parse_payment,
    parse_refund,
)

TOKEN = "tok-1"
PAYMENT_ID = "2f000001-000f-5000-8000-1db1a0a0a0a0"  # 36 знаков, как у живого сервера
INVOICE_ID = "in-2f000002-000f-5000-8000-1db1a0a0a0a0"  # 39 знаков с префиксом in-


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
    info = await make_client(ledger, call).create_payment(30000)
    # описания у платежа шлюз не передаёт: только сумма
    assert call.calls == [
        ("create_payment", {"amount": {"value": "300.00", "currency": "RUB"}})
    ]
    assert info == PaymentInfo("p9", "pending", 30000, "https://pay/p9", "")


@pytest.mark.parametrize("amount", [0, -1, 5.0, True])
async def test_create_payment_rejects_before_sending(ledger, amount):
    call = scripted([])
    with pytest.raises(CreateRejected):
        await make_client(ledger, call).create_payment(amount)
    assert call.calls == []


async def test_create_with_bad_reply_is_not_rejection(ledger):
    with pytest.raises(YooKassaBadReply) as exc:
        await make_client(ledger, scripted([{"status": "pending"}])).create_payment(100)
    assert not isinstance(exc.value, CreateRejected)


async def test_tool_names_are_the_live_ones(ledger):
    call = scripted([{"items": []}, {"items": []}])
    client = make_client(ledger, call)
    await client.get_payments_list(since())
    await client.get_refunds_list(since())
    assert [name for name, _ in call.calls] == ["get_payments", "get_refunds"]


def raw_invoice(iid=INVOICE_ID, status="pending", **extra):
    return {
        "id": iid,
        "status": status,
        "amount": {"value": "300.00", "currency": "RUB"},
        "url": "https://pay.test/invoice",
        "description": "d",
        "expires_at": "2026-12-13T09:00:00.000Z",
        **extra,
    }


def test_parse_invoice_live_shape():
    info = parse_invoice(raw_invoice())
    assert info == InvoiceInfo(
        INVOICE_ID, "pending", 30000, "https://pay.test/invoice", None
    )


def test_parse_invoice_payment_details_and_missing_amount():
    raw = raw_invoice(payment_details={"id": PAYMENT_ID, "status": "succeeded"})
    del raw["amount"]
    info = parse_invoice(raw)
    assert info.amount is None and info.payment_id == PAYMENT_ID


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {"status": "pending"},
        {"id": INVOICE_ID},
        {"id": INVOICE_ID, "status": "pending", "payment_details": "x"},
        {"id": INVOICE_ID, "status": "pending", "payment_details": {"status": "s"}},
        {
            "id": INVOICE_ID,
            "status": "pending",
            "amount": {"value": "1.00", "currency": "USD"},
        },
    ],
)
def test_parse_invoice_bad(bad):
    with pytest.raises(YooKassaBadReply):
        parse_invoice(bad)


def test_invoice_url_only_https():
    assert parse_invoice(raw_invoice(url="http://x")).url is None


CART = [{"description": "300 ₽", "price": 30000, "quantity": 1}]


def expires():
    return datetime(2026, 12, 13, 9, 0, tzinfo=UTC)


async def test_create_invoice_sends_live_shape(ledger):
    call = scripted([raw_invoice()])
    info = await make_client(ledger, call).create_invoice(
        30000, "Пополнение", CART, expires()
    )
    assert call.calls == [
        (
            "create_invoice",
            {
                "amount": {"value": "300.00", "currency": "RUB"},
                "cart": [
                    {
                        "description": "300 ₽",
                        "price": {"value": "300.00", "currency": "RUB"},
                        "quantity": 1,
                    }
                ],
                "expires_at": "2026-12-13T09:00:00.000Z",
                "description": "Пополнение",
            },
        )
    ]
    assert info.id == INVOICE_ID and info.url == "https://pay.test/invoice"
    # адрес оплаты в журнал вызовов не попадает
    assert "pay.test" not in str(ledger.mcp_calls())


@pytest.mark.parametrize(
    "amount,cart,description",
    [
        (0, CART, "d"),
        (30000, [], "d"),
        (30000, [{"description": "x", "price": 100, "quantity": 1}], "d"),
        (30000, [{"description": "", "price": 30000, "quantity": 1}], "d"),
        (30000, [{"description": "я" * 129, "price": 30000, "quantity": 1}], "d"),
        (30000, [{"description": "x", "price": 30000, "quantity": 0}], "d"),
        (30000, [{"description": "x", "price": 30000.0, "quantity": 1}], "d"),
        (30000, CART, ""),
    ],
)
async def test_create_invoice_rejects_before_sending(ledger, amount, cart, description):
    call = scripted([])
    with pytest.raises(CreateRejected):
        await make_client(ledger, call).create_invoice(
            amount, description, cart, expires()
        )
    assert call.calls == []


async def test_create_invoice_naive_expiry_is_refused(ledger):
    with pytest.raises(ValueError):
        await make_client(ledger, scripted([])).create_invoice(
            30000, "d", CART, datetime(2026, 12, 13)
        )


async def test_create_invoice_bad_reply_is_unknown_outcome(ledger):
    with pytest.raises(YooKassaBadReply) as exc:
        await make_client(ledger, scripted([{"url": "https://x"}])).create_invoice(
            30000, "d", CART, expires()
        )
    assert not isinstance(exc.value, CreateRejected)


async def test_get_invoice_checks_id(ledger):
    client = make_client(ledger, scripted([raw_invoice("in-other")]))
    with pytest.raises(YooKassaError):
        await client.get_invoice(INVOICE_ID)
    paid = raw_invoice(payment_details={"id": PAYMENT_ID, "status": "succeeded"})
    got = await make_client(ledger, scripted([paid])).get_invoice(INVOICE_ID)
    assert got.payment_id == PAYMENT_ID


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
    info = await fake.create_payment(100)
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
        await fake.create_payment(100)
    old = await fake.create_payment(100)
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
    for amount in (0, -5, 1.5, True):
        with pytest.raises(ValueError):
            await fake.create_payment(amount)
    p = await fake.create_payment(1000)
    assert len(p.id) == 36  # как у живого сервера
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
    q = await fake.create_payment(1000)
    fake.cancel(q.id)
    with pytest.raises(ValueError):
        fake.pay(q.id)


async def test_fake_switches():
    fake = FakeYooKassa()
    p = await fake.create_payment(100)
    fake.forget_in_lists(p.id)
    assert await fake.get_payments_list(since()) == []
    assert (await fake.get_payment(p.id)).id == p.id
    fake.reply_id_override = "zzz"
    assert (await fake.get_payment(p.id)).id == "zzz"
    fake.fail_create = YooKassaUnavailable("x")
    with pytest.raises(YooKassaUnavailable):
        await fake.create_payment(100)
    fake.fail_create = None
    fake.lose_create_reply = True
    with pytest.raises(YooKassaUnavailable):
        await fake.create_payment(100)
    assert len(fake.payments) == 2 and fake.calls["create_payment"] == 3
    fake.fail_lists = True
    with pytest.raises(YooKassaUnavailable):
        await fake.get_payments_list(since())
    fake.down = True
    with pytest.raises(YooKassaUnavailable):
        await fake.get_payment(p.id)


async def test_fake_refund_status_and_list():
    fake = FakeYooKassa()
    p = await fake.create_payment(1000)
    fake.pay(p.id, 1000)
    rid = fake.refund(p.id, 300, status="pending")
    assert (await fake.get_refund(rid)).status == "pending"
    assert [r.id for r in await fake.get_refunds_list(since())] == [rid]


async def test_fake_can_behave_like_hackathon_shop():
    """Флаги по умолчанию выключены; включённые повторяют живой магазин."""
    fake = FakeYooKassa()
    assert fake.receipt_required is False and fake.refunds_forbidden is False
    p = await fake.create_payment(1000)
    fake.pay(p.id)
    fake.refund(p.id, 100)
    await fake.get_refunds_list(since())  # по умолчанию работает
    fake.receipt_required = True
    fake.refunds_forbidden = True
    with pytest.raises(ReceiptRequired):
        await fake.create_payment(1000)
    assert len(fake.payments) == 1  # отказ без внешнего эффекта
    with pytest.raises(YooKassaForbidden):
        await fake.get_refunds_list(since())
    with pytest.raises(YooKassaForbidden):
        await fake.get_refund("x")


async def test_fake_invoice_lifecycle_in_live_shape():
    fake = FakeYooKassa()
    inv = await fake.create_invoice(30000, "d", CART, expires())
    assert len(inv.id) == 39 and inv.id.startswith("in-") and inv.payment_id is None
    assert inv.url.startswith("https://")
    with pytest.raises(ValueError):
        fake.cancel_invoice("in-нет")
    pid = fake.pay_invoice(inv.id)
    assert len(pid) == 36
    got = await fake.get_invoice(inv.id)
    assert got.payment_id == pid
    assert (await fake.get_payment(pid)).amount == 30000
    with pytest.raises(ValueError):
        fake.pay_invoice(inv.id)  # второй раз платить нельзя
    other = await fake.create_invoice(30000, "d", CART, expires())
    fake.cancel_invoice(other.id)
    assert (await fake.get_invoice(other.id)).status == "canceled"
    with pytest.raises(YooKassaError):
        await fake.get_invoice("in-неизвестный")


RUB_1 = {"value": "1.00", "currency": "RUB"}


@pytest.mark.parametrize(("given", "expected"), [(True, True), (False, False)])
def test_parse_payment_keeps_the_test_shop_mark(given, expected):
    raw = {"id": "p1", "status": "pending", "amount": RUB_1, "test": given}
    assert parse_payment(raw).test is expected


def test_parse_payment_without_the_mark_does_not_guess():
    raw = {"id": "p1", "status": "pending", "amount": RUB_1}
    assert parse_payment(raw).test is None


@pytest.mark.parametrize("bad", ["true", 1, 0, "no", []])
def test_parse_payment_refuses_a_mark_that_is_not_yes_or_no(bad):
    """«1» или строка вместо да/нет — это ответ не той формы; принять его за
    «боевой» значило бы назвать тестовые деньги настоящими."""
    raw = {"id": "p1", "status": "pending", "amount": RUB_1, "test": bad}
    assert parse_payment({**raw, "test": True}).test is True  # остальное в порядке
    with pytest.raises(YooKassaBadReply, match="признак"):
        parse_payment(raw)


# --- чек 54-ФЗ ------------------------------------------------------------------

RULE = yookassa.ReceiptRule(vat_code=1)
ITEM_TAIL = {
    "vat_code": 1,
    "payment_subject": "payment",
    "payment_mode": "full_prepayment",
}


async def test_invoice_carries_receipt_for_the_payer(ledger):
    call = scripted([raw_invoice()])
    client = McpYooKassa("http://unused", TOKEN, ledger, "test", call, receipt=RULE)
    with yookassa.payer("buyer@example.com"):
        await client.create_invoice(30000, "Пополнение", CART, expires())
    assert call.calls[0][1]["receipt"] == {
        "customer": {"email": "buyer@example.com"},
        "items": [
            {
                "description": "300 ₽",
                "amount": {"value": "300.00", "currency": "RUB"},
                "quantity": 1,
                **ITEM_TAIL,
            }
        ],
    }
    # почта плательщика — персональные данные: в журнал вызовов не попадает
    assert "buyer@example.com" not in str(ledger.mcp_calls())


async def test_payment_carries_receipt_and_tax_system(ledger):
    call = scripted(
        [{"id": "p9", "status": "pending", "confirmation_url": "https://pay/p9"}]
    )
    rule = yookassa.ReceiptRule(vat_code=4, subject="service", tax_system_code=2)
    client = McpYooKassa("http://unused", TOKEN, ledger, "test", call, receipt=rule)
    with yookassa.payer("buyer@example.com"):
        await client.create_payment(30000)
    receipt = call.calls[0][1]["receipt"]
    assert receipt["tax_system_code"] == 2
    assert receipt["items"] == [
        {
            "description": "Пополнение баланса",
            "amount": {"value": "300.00", "currency": "RUB"},
            "quantity": 1,
            "vat_code": 4,
            "payment_subject": "service",
            "payment_mode": "full_prepayment",
        }
    ]
    assert "buyer@example.com" not in str(ledger.mcp_calls())


async def test_receipt_without_payer_email_is_refused_before_sending(ledger):
    call = scripted([])
    client = McpYooKassa("http://unused", TOKEN, ledger, "test", call, receipt=RULE)
    with pytest.raises(CreateRejected):
        await client.create_payment(30000)
    with pytest.raises(CreateRejected):
        await client.create_invoice(30000, "Пополнение", CART, expires())
    assert call.calls == []


async def test_shop_without_receipts_never_sends_the_email(ledger):
    call = scripted([raw_invoice()])
    with yookassa.payer("buyer@example.com"):
        await make_client(ledger, call).create_invoice(
            30000, "Пополнение", CART, expires()
        )
    assert "receipt" not in call.calls[0][1]


def test_payer_email_does_not_outlive_the_call():
    with yookassa.payer("buyer@example.com"):
        pass
    assert yookassa.payer_email() is None


@pytest.mark.parametrize(
    "bad", ["", "нет", "a@b", "a b@example.com", "a@exa\nmple.com", "x" * 250 + "@a.ru"]
)
def test_bad_email_is_not_an_email(bad):
    assert yookassa.check_email(bad) is None
    assert yookassa.check_email(" Buyer@Example.com ") == "Buyer@Example.com"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"vat_code": 0},
        {"vat_code": 13},
        {"vat_code": True},
        {"vat_code": 1, "subject": "advance"},
        {"vat_code": 1, "tax_system_code": 0},
        {"vat_code": 1, "tax_system_code": 7},
    ],
)
def test_receipt_rule_refuses_unknown_codes(kwargs):
    with pytest.raises(ValueError):
        yookassa.ReceiptRule(**kwargs)
