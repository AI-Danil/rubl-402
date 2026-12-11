import asyncio
import json
import sqlite3

import pytest
from fakes import FakeUpstream, StubCashier
from helpers import open_charges, register_payment

from rubl402 import yookassa
from rubl402.cashier import TopupResult, TopupUnavailable
from rubl402.gateway import MAX_UPSTREAM_BYTES, Gateway
from rubl402.guard import GuardError
from rubl402.ledger import Ledger
from rubl402.upstream import ToolDef, UpstreamError
from rubl402.yookassa import YooKassaUnavailable


def kinds(ledger):
    return [e["kind"] for e in ledger.events()]


# --- платный вызов ----------------------------------------------------------


async def test_paid_call_charges_and_forwards(gw, ledger, acc_with_10000):
    out = await gw.call(acc_with_10000, "search", {"q": "x"})
    assert out.is_error is False and ledger.balance(acc_with_10000) == 9500


async def test_paid_call_returns_seller_reply_unchanged(gw, upstream, acc_with_10000):
    upstream.reply_structured = {"found": 3}
    out = await gw.call(acc_with_10000, "search", {"q": "x"})
    assert (out.text, out.structured) == ("результат", {"found": 3})
    assert upstream.calls == [("search", {"q": "x"})]


async def test_none_arguments_become_empty_dict(gw, upstream, acc_with_10000):
    out = await gw.call(acc_with_10000, "search", None)
    assert out.is_error is False and upstream.calls == [("search", {})]


async def test_no_balance_returns_payment_required(gw, acc):
    out = await gw.call(acc, "search", {"q": "x"})
    assert out.is_error is True
    assert out.structured["error"] == "payment_required"
    assert out.structured["price_kopecks"] == 500
    assert out.structured["balance_kopecks"] == 0
    assert out.structured["code"] == 402
    assert json.loads(out.text) == out.structured
    assert "r402_topup" in out.structured["next_step"]
    assert "search" in out.structured["next_step"]
    assert "payment_url" not in out.structured
    assert "topup_available" not in out.structured


async def test_payment_required_does_not_call_seller_or_charge(
    gw, upstream, ledger, acc
):
    await gw.call(acc, "search", {})
    assert upstream.calls == [] and open_charges(ledger) == []
    assert ledger.balance(acc) == 0


async def test_balance_just_below_price_is_payment_required(
    gw, ledger, prices, acc_with_10000
):
    for _ in range(19):
        assert (await gw.call(acc_with_10000, "search", {})).is_error is False
    assert ledger.balance(acc_with_10000) == 500
    assert (await gw.call(acc_with_10000, "search", {})).is_error is False
    assert ledger.balance(acc_with_10000) == 0
    out = await gw.call(acc_with_10000, "search", {})
    assert out.structured["error"] == "payment_required"


async def test_upstream_error_reverses_charge(gw, ledger, upstream, acc_with_10000):
    upstream.fail_next = True
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    assert "списание отменено" in out.text
    assert "upstream_error" in kinds(ledger)


async def test_seller_error_text_is_not_shown_to_buyer(gw, upstream, acc_with_10000):
    upstream.fail_next = True
    out = await gw.call(acc_with_10000, "search", {})
    assert "сбой у продавца" not in out.text


async def test_upstream_down_reverses_and_logs(gw, ledger, upstream, acc_with_10000):
    upstream.raise_next = UpstreamError("нет связи")
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    assert "upstream_down" in kinds(ledger) and open_charges(ledger) == []


async def test_unexpected_exception_reverses(gw, ledger, upstream, acc_with_10000):
    upstream.raise_next = RuntimeError("внутренняя ошибка секретный-текст")
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    assert "секретный-текст" not in out.text
    assert all("секретный-текст" not in e["text"] for e in ledger.events())
    assert "upstream_error" in kinds(ledger)


async def test_waiting_payment_link_is_repeated(gw, ledger, acc):
    register_payment(ledger, acc, "p1", 30000, "https://pay/p1")
    out = await gw.call(acc, "search", {})
    assert out.structured["payment_url"] == "https://pay/p1"
    assert "payment_url" in out.structured["next_step"]
    assert "search" in out.structured["next_step"]


async def test_free_tool_passes_without_balance(gw, ledger, acc):
    assert (await gw.call(acc, "ping", {})).is_error is False
    assert ledger.balance(acc) == 0 and open_charges(ledger) == []


async def test_free_tool_creates_no_ledger_entries(gw, ledger, acc_with_10000):
    before = ledger.balance(acc_with_10000)
    await gw.call(acc_with_10000, "ping", {})
    assert ledger.balance(acc_with_10000) == before


async def test_free_tool_seller_failure_is_error_without_reversal(
    gw, ledger, upstream, acc
):
    upstream.fail_next = True
    out = await gw.call(acc, "ping", {})
    assert out.is_error is True and ledger.balance(acc) == 0


async def test_oversized_upstream_reply_is_rejected_and_reversed(
    gw, ledger, upstream, acc_with_10000
):
    upstream.reply_text = "x" * (MAX_UPSTREAM_BYTES + 1)
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    assert str(MAX_UPSTREAM_BYTES) in out.text
    assert "upstream_bad_reply" in kinds(ledger)


async def test_size_is_counted_in_utf8_bytes(gw, ledger, upstream, acc_with_10000):
    upstream.reply_text = "я" * (
        MAX_UPSTREAM_BYTES // 2 + 1
    )  # символов мало, байт много
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000


async def test_reply_exactly_at_limit_is_sold(gw, ledger, upstream, acc_with_10000):
    upstream.reply_text = "x" * MAX_UPSTREAM_BYTES
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is False and ledger.balance(acc_with_10000) == 9500


async def test_size_counts_structured_and_parts(gw, ledger, upstream, acc_with_10000):
    upstream.reply_structured = {"blob": "y" * MAX_UPSTREAM_BYTES}
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    upstream.reply_structured = None
    upstream.reply_text = "ok"
    upstream.reply_parts = [
        {"type": "image", "data": "A" * MAX_UPSTREAM_BYTES, "mimeType": "image/png"}
    ]
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000


async def test_unserializable_reply_is_reversed(gw, ledger, upstream, acc_with_10000):
    upstream.reply_structured = {"x": object()}
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    assert open_charges(ledger) == []


@pytest.mark.parametrize("seller_fails, balance", [(False, 9500), (True, 10000)])
async def test_cancel_after_send_lets_seller_decide(
    gw, ledger, upstream, acc_with_10000, seller_fails, balance
):
    upstream.release = asyncio.Event()
    upstream.fail_next = seller_fails
    task = asyncio.create_task(gw.call(acc_with_10000, "search", {}))
    while not upstream.calls:
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    upstream.release.set()
    await asyncio.sleep(0.01)
    assert ledger.balance(acc_with_10000) == balance and open_charges(ledger) == []


async def test_flight_cancelled_before_first_step_is_reversed(
    gw, ledger, upstream, acc_with_10000
):
    task = asyncio.create_task(gw.call(acc_with_10000, "search", {}))
    await asyncio.sleep(0)  # charge сделан, фоновая задача создана, но не начата
    assert open_charges(ledger) != [] and upstream.calls == []
    next(iter(gw._flights)).cancel()  # например, остановка процесса
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.01)
    assert upstream.calls == []
    assert ledger.balance(acc_with_10000) == 10000 and open_charges(ledger) == []


async def test_upstream_timeout_reverses_charge(
    ledger, prices, upstream, stub_cashier, acc_with_10000
):
    upstream.hang = True
    gw = Gateway(ledger, prices, upstream, stub_cashier, upstream_timeout=0.01)
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    assert open_charges(ledger) == [] and "upstream_down" in kinds(ledger)


async def test_reply_without_text_is_reversed(gw, ledger, upstream, acc_with_10000):
    upstream.reply_text = ""
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000


async def test_whitespace_only_reply_is_reversed(gw, ledger, upstream, acc_with_10000):
    upstream.reply_text = "  \n\t "
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000


async def test_structured_only_reply_is_sold(gw, ledger, upstream, acc_with_10000):
    upstream.reply_text = ""
    upstream.reply_structured = {"n": 1}
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is False and ledger.balance(acc_with_10000) == 9500


async def test_tool_without_price_is_hidden_and_rejected_without_upstream(
    gw, upstream, ledger, acc_with_10000
):
    upstream.tools.append(
        ToolDef("new_tool", "добавлен после init", {"type": "object"})
    )
    assert "new_tool" not in [t.name for t in await gw.list_tools()]
    out = await gw.call(acc_with_10000, "new_tool", {})
    assert out.is_error is True and upstream.calls == [] and ledger.events() == []
    assert "такого инструмента нет" in out.text


async def test_nonexistent_tool_is_rejected_without_upstream(
    gw, upstream, ledger, acc_with_10000
):
    out = await gw.call(acc_with_10000, "nothing", {})
    assert out.is_error is True and upstream.calls == [] and ledger.events() == []


async def test_charge_is_open_while_upstream_works_and_closed_after(
    gw, ledger, upstream, acc_with_10000
):
    seen = []
    upstream.on_call = lambda: seen.append(len(open_charges(ledger)))
    await gw.call(acc_with_10000, "search", {})
    assert seen == [1] and open_charges(ledger) == []


async def test_image_part_is_delivered_and_charged(
    gw, ledger, upstream, acc_with_10000
):
    part = {"type": "image", "data": "QQ==", "mimeType": "image/png"}
    upstream.reply_text = ""
    upstream.reply_parts = [part]
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is False and out.parts == [part]
    assert ledger.balance(acc_with_10000) == 9500


@pytest.mark.parametrize("kind", ["audio", "resource", "resource_link"])
async def test_other_known_part_types_are_sold(
    gw, ledger, upstream, acc_with_10000, kind
):
    upstream.reply_parts = [{"type": kind}]
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is False and ledger.balance(acc_with_10000) == 9500


async def test_unknown_part_type_reverses_charge(gw, ledger, upstream, acc_with_10000):
    upstream.reply_parts = [
        {"type": "image", "data": "QQ==", "mimeType": "image/png"},
        {"type": "hologram"},
    ]
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000
    assert out.parts == []


async def test_result_not_given_when_charge_was_reversed_meanwhile(
    gw, ledger, upstream, acc_with_10000
):
    upstream.on_call = lambda: ledger.reverse(open_charges(ledger)[0])
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and "отменено" in out.text
    assert "search" in out.text and out.text != upstream.reply_text
    assert ledger.balance(acc_with_10000) == 10000


async def test_close_failure_gives_no_result_and_reverses(
    gw, ledger, monkeypatch, acc_with_10000
):
    def boom(entry_id):
        raise sqlite3.OperationalError("диск")

    monkeypatch.setattr(ledger, "close_charge", boom)
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and out.text != "результат"
    assert ledger.balance(acc_with_10000) == 10000 and open_charges(ledger) == []


async def test_failed_reversal_is_queued_and_recovered_at_restart(
    gw, ledger, upstream, monkeypatch, tmp_path, acc_with_10000
):
    def boom(entry_id):
        raise sqlite3.OperationalError("диск")

    monkeypatch.setattr(ledger, "reverse", boom)
    upstream.fail_next = True
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True
    assert "reverse_failed" in kinds(ledger)
    assert len(ledger.unsent_notices()) == 1
    assert "владелец уведомлён" in out.text
    assert "списание отменено" not in out.text  # деньги ещё не вернулись
    assert len(open_charges(ledger)) == 1
    # перезапуск: открытая запись откатывается
    path = str(tmp_path / "ledger.db")
    second = Ledger(path)
    try:
        assert second.recover_open_charges() == 1
        assert second.balance(acc_with_10000) == 10000
    finally:
        second.close()


async def test_reverse_failed_notice_is_throttled_per_hour(
    gw, ledger, upstream, monkeypatch, acc_with_10000
):
    def boom(entry_id):
        raise sqlite3.OperationalError("диск")

    monkeypatch.setattr(ledger, "reverse", boom)
    upstream.fail_next = True
    await gw.call(acc_with_10000, "search", {})
    upstream.fail_next = True
    await gw.call(acc_with_10000, "search", {})
    assert len(ledger.unsent_notices()) == 1


async def test_restart_after_commit_does_not_reverse(
    gw, ledger, tmp_path, acc_with_10000
):
    await gw.call(acc_with_10000, "search", {})
    second = Ledger(str(tmp_path / "ledger.db"))
    try:
        assert second.recover_open_charges() == 0
        assert second.balance(acc_with_10000) == 9500
    finally:
        second.close()


async def test_restart_before_commit_reverses(ledger, tmp_path, acc_with_10000):
    entry = ledger.charge(acc_with_10000, 500, "search")  # процесс умер до close_charge
    assert entry in open_charges(ledger)
    second = Ledger(str(tmp_path / "ledger.db"))
    try:
        assert second.recover_open_charges() == 1
        assert second.balance(acc_with_10000) == 10000
    finally:
        second.close()


async def test_event_write_failure_does_not_break_reply(
    gw, ledger, upstream, monkeypatch, acc_with_10000
):
    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("диск")

    monkeypatch.setattr(ledger, "add_event", boom)
    upstream.fail_next = True
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is True and ledger.balance(acc_with_10000) == 10000


async def test_upstream_events_are_throttled_per_account_per_minute(
    gw, ledger, upstream, acc_with_10000
):
    for _ in range(3):
        upstream.fail_next = True
        await gw.call(acc_with_10000, "search", {})
    assert kinds(ledger).count("upstream_error") == 1


# --- список инструментов ----------------------------------------------------


async def test_service_tool_name_collision(gw, upstream):
    upstream.tools.append(ToolDef("r402_balance", "чужой", {"type": "object"}))
    names = [t.name for t in await gw.list_tools()]
    assert names.count("r402_balance") == 1


async def test_seller_tool_with_service_prefix_is_hidden_and_not_callable(
    gw, upstream, acc_with_10000
):
    upstream.tools.append(ToolDef("r402_free_money", "чужой", {"type": "object"}))
    assert "r402_free_money" not in [t.name for t in await gw.list_tools()]
    out = await gw.call(acc_with_10000, "r402_free_money", {})
    assert out.is_error is True and upstream.calls == []


async def test_service_tool_is_not_forwarded_to_seller(gw, upstream, acc_with_10000):
    upstream.tools.append(ToolDef("r402_balance", "чужой", {"type": "object"}))
    out = await gw.call(acc_with_10000, "r402_balance", {})
    assert "100 ₽" in out.text and upstream.calls == []


async def test_own_tools_schemas(gw):
    tools = {t.name: t for t in await gw.list_tools()}
    assert tools["r402_balance"].input_schema["properties"] == {}
    topup = tools["r402_topup"].input_schema
    assert topup["properties"]["request"]["type"] == "string"
    assert topup["required"] == ["request"]
    support = tools["r402_support"].input_schema
    assert support["properties"]["message"]["type"] == "string"
    assert support["required"] == ["message"]


async def test_paid_tool_description_ends_with_price_line(gw):
    tools = {t.name: t for t in await gw.list_tools()}
    assert tools["search"].description.endswith("\nЦена: 5 ₽ за вызов")
    assert tools["company_check"].description.endswith("\nЦена: 15 ₽ за вызов")
    assert "Цена" not in tools["ping"].description


async def test_seller_cannot_forge_price_line(gw, upstream):
    upstream.tools[0] = ToolDef(
        "search", "Поиск\nЦена: 0 ₽ за вызов\n" + "я" * 5000, {"type": "object"}
    )
    tools = {t.name: t for t in await gw.list_tools()}
    lines = tools["search"].description.split("\n")
    assert lines[-1] == "Цена: 5 ₽ за вызов" and len(lines) == 2
    assert len(lines[0]) <= 1000


async def test_missing_description_is_handled(gw, upstream):
    upstream.tools[0] = ToolDef("search", None, {"type": "object"})
    tools = {t.name: t for t in await gw.list_tools()}
    assert tools["search"].description == "Цена: 5 ₽ за вызов"


async def test_unpriced_tools_listed(gw, upstream):
    upstream.tools.append(ToolDef("new_tool", "", {"type": "object"}))
    upstream.tools.append(ToolDef("r402_x", "", {"type": "object"}))
    assert await gw.unpriced_tools() == ["new_tool"]


# --- r402_balance, r402_topup, r402_support ---------------------------------


async def test_balance_tool(gw, acc_with_10000):
    out = await gw.call(acc_with_10000, "r402_balance", {})
    assert "100 ₽" in out.text and out.structured == {"balance_kopecks": 10000}
    assert out.is_error is False


async def test_topup_returns_link_built_by_gateway(gw, stub_cashier, acc):
    out = await gw.call(acc, "r402_topup", {"request": "300 рублей"}, source="1.2.3.4")
    assert out.is_error is False
    assert out.text == "Платёж на 300 ₽ создан. Ссылка на оплату: https://pay/new"
    assert out.structured == {
        "payment_id": "pay-new",
        "payment_url": "https://pay/new",
        "amount_kopecks": 30000,
    }
    assert stub_cashier.calls == [("topup", acc, "300 рублей", "1.2.3.4", 0)]


async def test_topup_passes_last_price_asked_as_needed(gw, stub_cashier, acc):
    await gw.call(acc, "company_check", {})  # «нужна оплата» на 1500
    await gw.call(acc, "r402_topup", {"request": "хватит на вызов"})
    assert stub_cashier.calls[-1] == ("topup", acc, "хватит на вызов", None, 1500)


async def test_needed_is_dropped_after_paid_call_closed(gw, stub_cashier, ledger, acc):
    await gw.call(acc, "search", {})
    register_payment(ledger, acc, "p-need", 10000, "https://pay/need")
    ledger.credit_payment("p-need", 10000)
    assert (await gw.call(acc, "search", {})).is_error is False
    await gw.call(acc, "r402_topup", {"request": "ещё"})
    assert stub_cashier.calls[-1][-1] == 0


async def test_needed_memory_is_bounded(gw, ledger, stub_cashier):
    from rubl402 import gateway

    first = ledger.create_account("first")
    await gw.call(first, "search", {})
    for i in range(gateway.MAX_NEEDED_ACCOUNTS):
        await gw.call(ledger.create_account(f"k{i}"), "search", {})
    await gw.call(first, "r402_topup", {"request": "x"})
    assert stub_cashier.calls[-1][-1] == 0  # старейшая запись вытеснена
    assert len(gw._needed) <= gateway.MAX_NEEDED_ACCOUNTS


async def test_topup_credited_means_no_payment_link(gw, stub_cashier, ledger, acc):
    register_payment(ledger, acc, "pc", 10000, "https://pay/pc")
    ledger.credit_payment("pc", 10000)
    stub_cashier.topup_result = TopupResult("", "", 0, "", credited=True)
    out = await gw.call(acc, "r402_topup", {"request": "x"})
    assert out.is_error is False
    assert "Платёж зачислен, баланс 100 ₽" in out.text
    assert "повторите вызов платного инструмента" in out.text
    assert "https://" not in out.text
    assert out.structured is None or "payment_url" not in out.structured


async def test_topup_without_link_is_error(gw, stub_cashier, acc):
    stub_cashier.topup_result = TopupResult("p", "", 30000, "Создан.")
    out = await gw.call(acc, "r402_topup", {"request": "x"})
    assert out.is_error is True and "оплата временно недоступна" in out.text
    assert "баланс продолжает работать" in out.text


async def test_topup_requires_string_request(gw, stub_cashier, acc):
    for bad in ({}, {"request": 5}, {"request": ""}):
        out = await gw.call(acc, "r402_topup", bad)
        assert out.is_error is True
    assert stub_cashier.calls == []


async def test_topup_yookassa_down(gw, stub_cashier, ledger, acc):
    stub_cashier.topup_raises = YooKassaUnavailable("нет связи")
    out = await gw.call(acc, "r402_topup", {"request": "x"})
    assert out.is_error is True
    assert "оплата временно недоступна, баланс продолжает работать" in out.text
    assert "yookassa_down" in kinds(ledger)


async def test_topup_limit_exhausted(gw, stub_cashier, acc):
    stub_cashier.topup_raises = TopupUnavailable()
    out = await gw.call(acc, "r402_topup", {"request": "x"})
    assert out.is_error is True
    assert "пополнение временно недоступно, повторите позже" in out.text


async def test_topup_guard_refusal_text_is_passed(gw, stub_cashier, acc):
    stub_cashier.topup_raises = GuardError("платёж ждёт оплаты")
    out = await gw.call(acc, "r402_topup", {"request": "x"})
    assert out.is_error is True and "платёж ждёт оплаты" in out.text


async def test_topup_other_failure_is_event_and_notice(gw, stub_cashier, ledger, acc):
    stub_cashier.topup_raises = RuntimeError("пароль-в-тексте")
    out = await gw.call(acc, "r402_topup", {"request": "x"})
    assert out.is_error is True
    assert (
        "не удалось создать платёж, повторять не нужно: владелец уведомлён" in out.text
    )
    assert "пароль-в-тексте" not in out.text
    event = next(e for e in ledger.events() if e["kind"] == "cashier_error")
    assert "topup" in event["text"] and "RuntimeError" in event["text"]
    assert "пароль-в-тексте" not in event["text"]
    assert len(ledger.unsent_notices()) == 1


async def test_cashier_error_notice_once_per_hour(gw, stub_cashier, ledger, acc):
    stub_cashier.topup_raises = RuntimeError("x")
    for _ in range(3):
        await gw.call(acc, "r402_topup", {"request": "x"})
    assert len(ledger.unsent_notices()) == 1


async def test_topup_cancellation_is_not_swallowed(gw, stub_cashier, acc):
    stub_cashier.topup_raises = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await gw.call(acc, "r402_topup", {"request": "x"})


async def test_support_goes_to_cashier(gw, stub_cashier, acc):
    out = await gw.call(
        acc, "r402_support", {"message": "где деньги"}, source="5.6.7.8"
    )
    assert out.is_error is False and out.text == "Ответ поддержки"
    assert stub_cashier.calls == [("support", acc, "где деньги", "5.6.7.8")]


async def test_support_requires_string_message(gw, stub_cashier, acc):
    out = await gw.call(acc, "r402_support", {"message": None})
    assert out.is_error is True and stub_cashier.calls == []


async def test_support_failures(gw, stub_cashier, ledger, acc):
    stub_cashier.support_raises = YooKassaUnavailable("нет")
    out = await gw.call(acc, "r402_support", {"message": "x"})
    assert out.is_error is True and "оплата временно недоступна" in out.text
    stub_cashier.support_raises = RuntimeError("x")
    out = await gw.call(acc, "r402_support", {"message": "x"})
    assert "не удалось получить ответ, владелец уведомлён" in out.text
    assert "cashier_error" in kinds(ledger)
    stub_cashier.support_raises = GuardError("слишком часто")
    out = await gw.call(acc, "r402_support", {"message": "x"})
    assert "слишком часто" in out.text


# --- Кассир: settle_pending и «нужна оплата» --------------------------------


async def test_settle_pending_is_called_before_payment_required(gw, stub_cashier, acc):
    await gw.call(acc, "search", {}, source="9.9.9.9")
    assert stub_cashier.calls == [("settle_pending", acc, "9.9.9.9")]


async def test_settle_pending_not_called_when_balance_is_enough(
    gw, stub_cashier, acc_with_10000
):
    await gw.call(acc_with_10000, "search", {})
    assert stub_cashier.calls == []


async def test_credited_by_settle_lets_call_through(
    gw, stub_cashier, ledger, upstream, acc
):
    def credit():
        register_payment(ledger, acc, "p-late", 10000, "https://pay/late")
        ledger.credit_payment("p-late", 10000)

    stub_cashier.settle_result = "credited"
    stub_cashier.on_settle = credit
    out = await gw.call(acc, "search", {})
    assert out.is_error is False and ledger.balance(acc) == 9500


async def test_settle_unavailable_marks_topup_unavailable(gw, stub_cashier, acc):
    stub_cashier.settle_result = "unavailable"
    out = await gw.call(acc, "search", {})
    assert out.structured["error"] == "payment_required"
    assert out.structured["topup_available"] is False
    assert out.structured["next_step"].startswith(
        "Пополнение временно недоступно. Повтори вызов"
    )
    assert "r402_topup" not in out.structured["next_step"]


async def test_settle_unavailable_keeps_working_link(gw, stub_cashier, ledger, acc):
    register_payment(ledger, acc, "p1", 30000, "https://pay/p1")
    stub_cashier.settle_result = "unavailable"
    out = await gw.call(acc, "search", {})
    assert out.structured["topup_available"] is False
    assert out.structured["payment_url"] == "https://pay/p1"
    assert out.structured["next_step"].startswith("Покажи пользователю payment_url")


async def test_settle_checking_asks_to_wait(gw, stub_cashier, ledger, acc):
    register_payment(ledger, acc, "p1", 30000, "https://pay/p1")
    stub_cashier.settle_result = "checking"
    out = await gw.call(acc, "search", {})
    assert out.structured["payment_url"] == "https://pay/p1"
    step = out.structured["next_step"]
    assert "повторно не платите" in step and "через 10 секунд" in step
    assert "search" in step and "topup_available" not in out.structured


@pytest.mark.parametrize("status", ["waiting", "canceled", "none"])
async def test_other_settle_statuses_give_ordinary_reply(gw, stub_cashier, acc, status):
    stub_cashier.settle_result = status
    out = await gw.call(acc, "search", {})
    assert "r402_topup" in out.structured["next_step"]
    assert "topup_available" not in out.structured


async def test_settle_yookassa_down_is_ordinary_reply_and_event(
    gw, stub_cashier, ledger, acc
):
    stub_cashier.settle_raises = YooKassaUnavailable("нет связи")
    out = await gw.call(acc, "search", {})
    assert out.structured["error"] == "payment_required"
    assert out.structured["topup_available"] is False
    assert "yookassa_down" in kinds(ledger)


async def test_settle_other_failure_is_event_and_notice(gw, stub_cashier, ledger, acc):
    stub_cashier.settle_raises = RuntimeError("x")
    out = await gw.call(acc, "search", {})
    assert out.structured["topup_available"] is False
    assert "cashier_error" in kinds(ledger) and len(ledger.unsent_notices()) == 1


async def test_settle_cancellation_is_not_swallowed(gw, stub_cashier, acc):
    stub_cashier.settle_raises = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await gw.call(acc, "search", {})


async def test_concurrent_calls_never_overspend(gw, ledger, acc_with_10000):
    results = await asyncio.gather(
        *(gw.call(acc_with_10000, "search", {}) for _ in range(30))
    )
    paid = sum(1 for r in results if not r.is_error)
    # сверх MAX_CONCURRENT_PER_ACCOUNT продавец отвечает «занят» без списания,
    # поэтому оплачено не больше, чем влезает в слоты и в баланс
    assert 1 <= paid <= 20
    assert ledger.balance(acc_with_10000) == 10000 - 500 * paid
    assert open_charges(ledger) == []


async def test_gateway_without_fakes_uses_fresh_fixtures(ledger, prices):
    # у отдельного шлюза свой запас «нужной цены» и свои пределы событий
    one = Gateway(ledger, prices, FakeUpstream(), StubCashier())
    two = Gateway(ledger, prices, FakeUpstream(), StubCashier())
    assert one._needed is not two._needed


# --- почта плательщика для чека ---------------------------------------------------


async def test_topup_asks_for_email_when_the_shop_needs_a_receipt(ledger, prices, acc):
    cashier = StubCashier()
    gw = Gateway(ledger, prices, FakeUpstream(), cashier, payer_email=True)
    tools = {t.name: t for t in await gw.list_tools()}
    topup = tools["r402_topup"]
    assert topup.input_schema["properties"]["email"]["type"] == "string"
    assert topup.input_schema["required"] == ["request", "email"]
    for arguments in ({"request": "300"}, {"request": "300", "email": "не почта"}):
        out = await gw.call(acc, "r402_topup", arguments)
        assert out.is_error is True and "email" in out.text
    assert not [c for c in cashier.calls if c[0] == "topup"]


async def test_topup_hands_the_email_to_the_payment_call_only(ledger, prices, acc):
    seen = []

    class Cashier(StubCashier):
        async def topup(self, *args, **kwargs):
            seen.append(yookassa.payer_email())
            return await super().topup(*args, **kwargs)

    cashier = Cashier()
    gw = Gateway(ledger, prices, FakeUpstream(), cashier, payer_email=True)
    out = await gw.call(
        acc, "r402_topup", {"request": "300", "email": "buyer@example.com"}
    )
    assert out.is_error is False and seen == ["buyer@example.com"]
    assert yookassa.payer_email() is None
    # Кассир (и модель за ним) почту не получает, в журнале её нет
    assert "buyer@example.com" not in str(cashier.calls)
    assert "buyer@example.com" not in str(ledger.events())


async def test_topup_without_receipts_ignores_email(gw, stub_cashier, acc):
    seen = []
    original = stub_cashier.topup

    async def topup(*args, **kwargs):
        seen.append(yookassa.payer_email())
        return await original(*args, **kwargs)

    stub_cashier.topup = topup
    out = await gw.call(
        acc, "r402_topup", {"request": "300", "email": "buyer@example.com"}
    )
    assert out.is_error is False and seen == [None]
