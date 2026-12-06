import asyncio
import json

import httpx2
import pytest

from rubl402.notify import (
    TelegramNotifier,
    deliver_outbox,
    parse_chat_id,
)


def make_bot(ledger, respond, **kw):
    requests = []

    def handle(req):
        method = req.url.path.split("/")[-1]
        payload = json.loads(req.content)
        requests.append((method, payload))
        return respond(method, payload)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle))
    return TelegramNotifier("tok", "42", ledger, http_client=client, **kw), requests


def ok(*args):
    return httpx2.Response(200, json={"ok": True, "result": True})


def approval(ledger, acc):
    return ledger.create_approval(
        "compensation",
        {"account_id": acc, "amount": 120, "reason": "сбой"},
        notice="согласуйте",
    )


def callback(ledger, aid, *, owner=42, chat=42, action="approve", nonce=None):
    nonce = nonce or ledger.approval(aid)["nonce"]
    return {
        "callback_query": {
            "id": "c",
            "from": {"id": owner},
            "message": {"chat": {"id": chat, "type": "private"}},
            "data": f"{action}:{aid}:{nonce}",
        }
    }


async def test_buttons_identity_and_replay(ledger, acc):
    bot, requests = make_bot(ledger, ok)
    aid = approval(ledger, acc)
    assert await deliver_outbox(ledger, bot) == 1
    buttons = requests[0][1]["reply_markup"]["inline_keyboard"][0]
    assert {b["callback_data"] for b in buttons} == {
        callback(ledger, aid, action=a)["callback_query"]["data"]
        for a in ("approve", "reject")
    }
    for u in [
        callback(ledger, aid, owner=99),
        callback(ledger, aid, chat=99),
        callback(ledger, aid, nonce="xxxxxxxx"),
    ]:
        await bot.handle_update(u)
        assert ledger.balance(acc) == 0
    await bot.handle_update(callback(ledger, aid))
    other, _ = make_bot(ledger, ok)
    await other.handle_update(callback(ledger, aid))
    assert ledger.balance(acc) == 120
    await bot.aclose()
    await other.aclose()


@pytest.mark.parametrize("bad", ["-9", "0", "a", "1.1"])
def test_private_chat_only(bad):
    with pytest.raises(ValueError):
        parse_chat_id(bad)


async def test_delivery_concurrency_and_resolved_approval(ledger, acc):
    aid = approval(ledger, acc)
    ledger.apply_approval(aid, False)
    ledger.enqueue_notice("первое")
    ledger.enqueue_notice("второе")
    bot, requests = make_bot(ledger, ok)
    await asyncio.gather(deliver_outbox(ledger, bot), deliver_outbox(ledger, bot))
    assert [p["text"] for _, p in requests] == ["первое", "второе"]
    assert not ledger.unsent_notices()
    await bot.aclose()


@pytest.mark.parametrize(
    "status,description",
    [(401, "bad"), (400, "Bad Request: chat not found"), (429, "slow")],
)
async def test_bot_outage_retains_and_mirrors(ledger, acc, status, description):
    ledger.enqueue_notice("первое")
    approval(ledger, acc)

    def refuse(*args):
        return httpx2.Response(
            status, json={"ok": False, "error_code": status, "description": description}
        )

    bot, _ = make_bot(ledger, refuse)
    for _ in range(6):
        await deliver_outbox(ledger, bot)
    assert len(ledger.unsent_notices()) == 2
    kinds = [event["kind"] for event in ledger.events()]
    assert kinds.count("owner_notice") == kinds.count("owner_approval_request") == 1
    await bot.aclose()


async def test_bad_message_needs_accepted_neighbor(ledger):
    def refuse(_, payload):
        if payload["text"] == "плохое":
            return httpx2.Response(
                400,
                json={
                    "error_code": 400,
                    "description": "Bad Request: message is too long",
                },
            )
        return ok()

    bot, _ = make_bot(ledger, refuse)
    ledger.enqueue_notice("плохое")
    for _ in range(5):
        await deliver_outbox(ledger, bot)
    assert ledger.unsent_notices()
    ledger.enqueue_notice("хорошее")
    assert await deliver_outbox(ledger, bot) == 1
    assert not ledger.unsent_notices()
    assert any(x["kind"] == "notice_dropped" for x in ledger.events())
    await bot.aclose()


async def test_network_outage_copies_notice_to_events_once(ledger, acc, caplog):
    import logging

    from rubl402.notify import STALL_PASSES

    ledger.enqueue_notice("Сбой проверки")
    approval(ledger, acc)
    online = False

    def server(method, payload):
        if not online:
            raise httpx2.ConnectError("mock failure")
        return ok()

    with caplog.at_level(logging.INFO):
        bot, requests = make_bot(ledger, server)
        for _ in range(STALL_PASSES + 1):
            await deliver_outbox(ledger, bot)
        events = ledger.events()
        assert sum(e["kind"] == "owner_notice" for e in events) == 1
        assert sum(e["kind"] == "owner_approval_request" for e in events) == 1
        assert all("/bottok/" not in e["text"] for e in events)
        online = True
        assert await deliver_outbox(ledger, bot) == 2
        assert await deliver_outbox(ledger, bot) == 0
        assert requests[-1][0] == "sendMessage"
        assert "/bottok/" not in caplog.text
        await bot.aclose()


async def test_rejected_prefix_does_not_hide_approval(ledger, acc):
    for text in ["первое", "второе"]:
        ledger.enqueue_notice(text)
    aid = approval(ledger, acc)

    def respond(_, payload):
        if "reply_markup" in payload:
            return ok()
        return httpx2.Response(
            400, json={"error_code": 400, "description": "message is too long"}
        )

    bot, requests = make_bot(ledger, respond)
    for _ in range(12):
        await deliver_outbox(ledger, bot)
    approvals = [p for _, p in requests if "reply_markup" in p]
    assert len(approvals) == 1 and str(aid) in str(approvals)
    assert not ledger.unsent_notices()
    await bot.aclose()


async def test_many_rejected_items_leave_room_for_new_notice_and_stop_on_outage(ledger):
    for _ in range(52):
        nid = ledger.enqueue_notice("сломано")
        for _ in range(5):
            ledger.fail_notice(nid)
    ledger.enqueue_notice("важное")
    offline = True

    def respond(_, payload):
        if offline:
            return httpx2.Response(401, json={"error_code": 401})
        if payload["text"] == "важное":
            return ok()
        return httpx2.Response(
            400, json={"error_code": 400, "description": "message is too long"}
        )

    bot, requests = make_bot(ledger, respond)
    assert await deliver_outbox(ledger, bot) == 0 and len(requests) == 1
    assert len(ledger.unsent_notices(100)) == 53
    offline = False
    assert await deliver_outbox(ledger, bot) == 1
    assert requests[-1][1]["text"] == "важное" and len(requests) <= 8
    await bot.aclose()


async def test_poll_retries_bad_update_and_continues(ledger, acc, monkeypatch):
    aid = approval(ledger, acc)
    update = {"update_id": 11, **callback(ledger, aid)}
    failures = 0

    def respond(method, payload):
        nonlocal failures
        if method == "getUpdates":
            if failures == 0:
                failures += 1
                raise RuntimeError("первая итерация")
            if payload["offset"] > 11:
                raise asyncio.CancelledError
            return httpx2.Response(200, json={"ok": True, "result": [update]})
        return ok()

    async def skip(_):
        pass

    bot, requests = make_bot(ledger, respond, sleep=skip)

    async def fail(_):
        raise ValueError("плохое обновление")

    monkeypatch.setattr(bot, "handle_update", fail)
    with pytest.raises(asyncio.CancelledError):
        await bot.poll_forever()
    assert any(p.get("text", "").startswith("Не обработано") for _, p in requests)
    assert requests[-1][1]["offset"] == 12
    assert ledger.approval(aid)["status"] == "pending"
    await bot.aclose()


async def test_reject_button_and_revoked_request(ledger, acc):
    aid = approval(ledger, acc)
    ledger.revoke_account(acc)
    bot, requests = make_bot(ledger, ok)
    await deliver_outbox(ledger, bot)
    assert "отозван" in requests[0][1]["text"]
    await bot.handle_update(callback(ledger, aid, action="reject"))
    assert ledger.balance(acc) == 0 and ledger.approval(aid)["status"] == "rejected"
    await bot.aclose()


async def test_auditor_delivers_sixty_findings_in_full(auditor, notifier, monkeypatch):
    findings = [f"Проверка {i}: " + "А" * 80 for i in range(60)]

    async def reconcile(report):
        report.problems.extend(findings)

    monkeypatch.setattr(auditor, "_reconcile", reconcile)
    assert await auditor.run_once() == "reported"
    assert all(f in "\n".join(notifier.messages) for f in findings)


async def test_log_notifier_records_approval_command(ledger, acc):
    from rubl402.notify import LogNotifier

    aid = approval(ledger, acc)
    assert await deliver_outbox(ledger, LogNotifier(ledger)) == 1
    assert f"rubl402 approve {aid}" in ledger.events()[0]["text"]
