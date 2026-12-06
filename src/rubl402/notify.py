"""Уведомления владельцу через очередь SQLite и личный чат Telegram."""

import asyncio
import logging
import re
import time
from typing import Protocol
from weakref import WeakKeyDictionary

import httpx2

from rubl402.ledger import EventThrottle, Ledger

STALL_PASSES = 10
MAX_MESSAGE_FAILURES = 5
DECISION = re.compile(r"(approve|reject):([1-9][0-9]{0,18}):([a-z0-9]{8})")
_log = logging.getLogger(__name__)
_locks = WeakKeyDictionary()
_states = WeakKeyDictionary()


class Notifier(Protocol):
    async def notify(self, text: str) -> None: ...
    async def request_approval(self, approval_id: int, text: str) -> None: ...


def quiet_http_logs() -> None:
    for name in ("httpx2", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def parse_chat_id(raw: str) -> str:
    text = raw.strip()
    if not re.fullmatch(r"[1-9][0-9]{0,18}", text):
        raise ValueError("TELEGRAM_CHAT_ID должен содержать номер личного чата")
    return text


def _approval_text(approval_id: int, text: str) -> str:
    return f"Согласование {approval_id}. rubl402 approve {approval_id} / rubl402 reject {approval_id}. {text}"


class LogNotifier:
    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger

    async def notify(self, text: str) -> None:
        self.ledger.add_event("owner_notice", text)

    async def request_approval(self, approval_id: int, text: str) -> None:
        self.ledger.add_event(
            "owner_approval_request", _approval_text(approval_id, text)
        )


class TelegramError(Exception):
    """Содержит только код и категорию. Ответ бота и URL могут содержать секрет."""

    def __init__(self, code: int | None = None, *, chat_missing: bool = False):
        self.code = code
        self.bot_failure = code in {401, 403, 404, 408, 429} or chat_missing
        self.bad_message = code == 400 and not chat_missing
        super().__init__(
            "Telegram недоступен" if code is None else f"Ошибка Telegram {code}"
        )


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        chat_id: str,
        ledger: Ledger,
        *,
        http_client=None,
        sleep=asyncio.sleep,
        clock=time.monotonic,
    ):
        token = token.strip()
        if not token or any(c.isspace() for c in token):
            raise ValueError("Неверный формат TELEGRAM_TOKEN")
        self.chat_id = parse_chat_id(chat_id)
        self._base = f"https://api.telegram.org/bot{token}/"
        self._http = (
            http_client
            if http_client is not None
            else httpx2.AsyncClient(follow_redirects=False)
        )
        self._ledger = ledger
        self._sleep = sleep
        self._events = EventThrottle(ledger, 1800, clock)
        quiet_http_logs()

    async def aclose(self):
        await self._http.aclose()

    async def _call(self, method, payload, *, timeout=15):
        try:
            res = await self._http.post(
                self._base + method, json=payload, timeout=timeout
            )
        except Exception:  # noqa: BLE001 - исключение транспорта может содержать URL с токеном
            raise TelegramError() from None
        try:
            body = res.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if res.status_code != 200 or body.get("ok") is not True:
            code = body.get("error_code") if res.status_code == 200 else res.status_code
            raise TelegramError(
                code if type(code) is int else None,
                chat_missing="chat not found"
                in str(body.get("description", "")).lower(),
            )
        return body.get("result")

    async def probe(self):
        await self._call("getMe", {})

    async def notify(self, text):
        await self._call("sendMessage", {"chat_id": self.chat_id, "text": text})

    async def request_approval(self, approval_id, text):
        approval = self._ledger.approval(approval_id)
        if not approval or approval["status"] != "pending":
            return
        buttons = [
            {
                "text": title,
                "callback_data": f"{action}:{approval_id}:{approval['nonce']}",
            }
            for action, title in (("approve", "Подтвердить"), ("reject", "Отклонить"))
        ]
        await self._call(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": text,
                "reply_markup": {"inline_keyboard": [buttons]},
            },
        )

    async def handle_update(self, update: dict) -> None:
        query = update.get("callback_query")
        if not isinstance(query, dict):
            return
        chat = (query.get("message") or {}).get("chat") or {}
        if (
            str((query.get("from") or {}).get("id")) != self.chat_id
            or str(chat.get("id")) != self.chat_id
            or chat.get("type") != "private"
        ):
            return
        data = query.get("data")
        match = DECISION.fullmatch(data) if isinstance(data, str) else None
        if (
            match is None
            or int(match[2]) >= 2**63
            or not isinstance(query.get("id"), str)
        ):
            return
        aid = int(match[2])
        row = self._ledger.approval(aid)
        if not row or row["nonce"] != match[3]:
            return
        result = self._ledger.apply_approval(aid, match[1] == "approve")
        message = "Подтверждено" if result.approved else "Отклонено"
        if result.reason == "revoked":
            message = "Отклонено: ключ счёта отозван"
        await self._call(
            "answerCallbackQuery", {"callback_query_id": query["id"], "text": message}
        )

    async def poll_forever(self) -> None:
        offset = 0
        delay = 1
        failed_id = None
        attempts = 0
        while True:
            try:
                updates = await self._call(
                    "getUpdates",
                    {
                        "offset": offset,
                        "timeout": 25,
                        "allowed_updates": ["callback_query"],
                    },
                    timeout=40,
                )
                if not isinstance(updates, list):
                    raise TelegramError()
                for update in updates:
                    uid = update["update_id"]
                    if type(uid) is not int or uid < offset:
                        continue
                    try:
                        await self.handle_update(update)
                    except Exception:
                        attempts = attempts + 1 if failed_id == uid else 1
                        failed_id = uid
                        if attempts < 3:
                            raise
                        self._ledger.add_event(
                            "telegram_update_skipped",
                            "Нажатие пропущено после трёх попыток",
                        )
                        offset = uid + 1
                        query_id = (update.get("callback_query") or {}).get("id")
                        if query_id:
                            await self._call(
                                "answerCallbackQuery",
                                {
                                    "callback_query_id": query_id,
                                    "text": "Не обработано, повторите",
                                },
                            )
                    offset = uid + 1
                    attempts = 0
                delay = 1
            except Exception as exc:  # noqa: BLE001 - опрос восстанавливается после сбоев
                if isinstance(exc, TelegramError) and exc.code == 409:
                    self._events.event(
                        "telegram_conflict", "Конфликт getUpdates: один бот — один шлюз"
                    )
                else:
                    self._events.event("telegram_failed", "Сбой опроса Telegram")
                await self._sleep(delay)
                delay = min(60, delay * 2)


async def _send(ledger, notifier, entry):
    aid = entry["approval_id"]
    if aid is None:
        await notifier.notify(entry["text"])
    else:
        row = ledger.approval(aid)
        if not row or row["status"] != "pending":
            ledger.drop_notice(entry["id"])
            return False
        text = entry["text"]
        if ledger.account_revoked(row["payload"]["account_id"]):
            text = "Счёт отозван. " + text
        await notifier.request_approval(aid, text)
    ledger.mark_notice_sent(entry["id"])
    return True


async def deliver_outbox(ledger: Ledger, notifier: Notifier) -> int:
    loop = asyncio.get_running_loop()
    lock = _locks.setdefault(loop, asyncio.Lock())
    async with lock:
        sent = 0
        rejected = []
        state = _states.setdefault(ledger, {"stalls": 0, "warning_at": None})
        for entry in ledger.unsent_notices(retry_threshold=MAX_MESSAGE_FAILURES):
            try:
                accepted = await _send(ledger, notifier, entry)
            except Exception as exc:  # noqa: BLE001 - очередь хранится до следующей попытки
                now = time.monotonic()
                if state["warning_at"] is None or now - state["warning_at"] >= 1800:
                    ledger.add_event("notify_failed", "Уведомления ожидают доставки")
                    _log.warning(
                        "Уведомления ожидают доставки; проверьте события владельца"
                    )
                    state["warning_at"] = now
                state["stalls"] += 1
                if (isinstance(exc, TelegramError) and exc.bot_failure) or state[
                    "stalls"
                ] >= STALL_PASSES:
                    ledger.mirror_unsent_notices()
                if (
                    isinstance(exc, TelegramError)
                    and exc.bad_message
                    and ledger.fail_notice(entry["id"]) >= MAX_MESSAGE_FAILURES
                ):
                    rejected.append(entry["id"])
                    # Нужен один успешный сосед для подтверждения частного отказа.
                    if not sent:
                        continue
                break
            if accepted:
                sent += 1
                state["stalls"] = 0
        if sent:
            for notice_id in rejected:
                ledger.drop_notice(notice_id)
                ledger.add_event(
                    "notice_dropped",
                    f"Уведомление {notice_id} отклонено Telegram пять раз",
                )
        return sent
