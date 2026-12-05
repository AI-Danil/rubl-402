"""Клиент MCP ЮKassa: пять инструментов, которыми пользуются Кассир и Ревизор.

Имена полей ответа ниже — ДОПУЩЕНИЯ: пробы на живом токене ещё не было
(docs/superpowers/probe-notes.md, проба 1). Менять только здесь.
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx2
from mcp import ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client

from rubl402.ledger import Ledger
from rubl402.money import to_kopecks, to_value

# httpx2 и httpcore на INFO пишут адрес запроса; токен бота живёт рядом.
for _name in ("httpx2", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

# --- допущения о форме ответов (проба 1) ------------------------------------
ARG_SINCE = "created_at_gte"  # допущение: фильтр по дате создания
ARG_CURSOR = "next_cursor"  # допущение: курсор передаётся под тем же именем
LIST_FIELD = "items"  # допущение: поле со списком в ответе get_*_list
CURSOR_FIELD = "next_cursor"  # допущение: курсор следующей страницы в ответе
URL_FIELD = "confirmation_url"  # допущение: плоско или внутри "confirmation"
URL_PARENT = "confirmation"
DATE_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"  # допущение: ISO 8601 с «Z»
# -----------------------------------------------------------------------------

YOOKASSA_TIMEOUT_S = 30
LIST_DEADLINE_S = 120
MAX_PAGES = 1000
PAGE_LIMIT = 100
MAX_DESCRIPTION = 128
_LOG_TEXT = 200

TRANSPORT_ERRORS = (httpx2.HTTPError, OSError, TimeoutError, MCPError)

_clock = time.monotonic


@dataclass
class PaymentInfo:
    id: str
    status: str
    amount: int
    confirmation_url: str | None
    description: str


@dataclass
class RefundInfo:
    id: str
    payment_id: str
    status: str
    amount: int


class YooKassaUnavailable(Exception):
    """Сеть, таймаут, ошибка протокола. На create_* исход НЕИЗВЕСТЕН: повторять нельзя."""


class YooKassaListTooSlow(YooKassaUnavailable):
    """Обход списка не уложился в LIST_DEADLINE_S."""


class YooKassaError(Exception):
    """Общая ошибка; сама по себе не подтверждает отсутствие платежа."""


class CreateRejected(YooKassaError):
    """Создание достоверно отклонено без внешнего эффекта."""


class YooKassaBadReply(YooKassaError):
    """Ответ пришёл, но не разобрался: на создании это «неизвестно, создан ли»."""


class _ToolIsError(YooKassaError):
    """Инструмент вернул is_error; на создании превращается в YooKassaBadReply."""


class YooKassa(Protocol):
    async def create_payment(self, amount: int, description: str) -> PaymentInfo: ...
    async def get_payment(self, payment_id: str) -> PaymentInfo: ...
    async def get_payments_list(
        self, since: datetime, status: str | None = None
    ) -> list[PaymentInfo]: ...
    async def get_refund(self, refund_id: str) -> RefundInfo: ...
    async def get_refunds_list(self, since: datetime) -> list[RefundInfo]: ...


# --- разбор ответов -----------------------------------------------------------


def _read_amount(raw: dict, default: int | None) -> int:
    amount = raw.get("amount")
    if amount is None and default is not None:
        return default
    if not isinstance(amount, dict) or amount.get("currency") != "RUB":
        raise YooKassaBadReply("сумма в ответе не в рублях или без валюты")
    try:
        return to_kopecks(amount.get("value"))
    except ValueError:
        raise YooKassaBadReply("сумма в ответе не разобралась") from None


def _read_url(raw: dict) -> str | None:
    url = raw.get(URL_FIELD)
    if url is None and isinstance(raw.get(URL_PARENT), dict):
        url = raw[URL_PARENT].get(URL_FIELD)
    if isinstance(url, str) and url.startswith("https://"):
        return url
    return None


def _need_str(raw: dict, name: str) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or not value:
        raise YooKassaBadReply(f"в ответе нет поля {name}")
    return value


def parse_payment(
    raw: object, *, default_amount: int | None = None, default_description: str = ""
) -> PaymentInfo:
    if not isinstance(raw, dict):
        raise YooKassaBadReply("платёж в ответе не объект")
    description = raw.get("description", default_description)
    if not isinstance(description, str):
        raise YooKassaBadReply("описание платежа не строка")
    return PaymentInfo(
        id=_need_str(raw, "id"),
        status=_need_str(raw, "status"),
        amount=_read_amount(raw, default_amount),
        confirmation_url=_read_url(raw),
        description=description,
    )


def parse_refund(raw: object) -> RefundInfo:
    if not isinstance(raw, dict):
        raise YooKassaBadReply("возврат в ответе не объект")
    return RefundInfo(
        id=_need_str(raw, "id"),
        payment_id=_need_str(raw, "payment_id"),
        status=_need_str(raw, "status"),
        amount=_read_amount(raw, None),
    )


# --- клиент -------------------------------------------------------------------


def _leaves(group: BaseException) -> list[BaseException]:
    if isinstance(group, BaseExceptionGroup):
        return [leaf for sub in group.exceptions for leaf in _leaves(sub)]
    return [group]


class McpYooKassa:
    def __init__(
        self,
        url: str,
        token: str,
        ledger: Ledger,
        actor: str,
        call_tool: Callable[[str, dict], Awaitable[dict]] | None = None,
    ) -> None:
        if not token:
            raise ValueError("токен MCP ЮKassa пуст")
        self._url = url
        self._token = token
        self._ledger = ledger
        self._actor = actor
        self._call_tool = call_tool or self._sdk_call
        self.last_skipped = 0
        self.last_skipped_ids: list[str] = []

    # -- служебное --

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "***")

    def _safe(self, exc: BaseException) -> str:
        """Токен вырезается до обрезки, иначе его хвост уцелеет."""
        return self._redact(f"{type(exc).__name__}: {exc}")[:_LOG_TEXT]

    def _log(self, tool: str, args: dict, ok: bool, summary: str) -> None:
        try:
            self._ledger.log_mcp_call(
                self._actor, tool, args, ok, self._redact(summary)[:_LOG_TEXT]
            )
        except Exception:  # noqa: BLE001 - сбой журнала не должен ронять результат вызова
            logging.getLogger(__name__).warning(
                "не удалось записать вызов MCP в журнал"
            )

    async def _sdk_call(self, name: str, args: dict) -> dict:
        failure: Exception | None = None
        result = None
        try:
            async with (
                httpx2.AsyncClient(
                    headers={"Authorization": f"Bearer {self._token}"},
                    timeout=httpx2.Timeout(YOOKASSA_TIMEOUT_S),
                ) as http,
                streamable_http_client(url=self._url, http_client=http) as (
                    read,
                    write,
                ),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                result = await session.call_tool(name, args)
        except Exception as exc:
            if (
                isinstance(exc, BaseExceptionGroup)
                and exc.split(asyncio.CancelledError)[0] is not None
            ):
                raise
            failure = exc
        if failure is not None:
            raise YooKassaUnavailable(
                f"вызов {name} не удался: {self._safe(failure)}"
            ) from None
        # is_error разбирается вне блока транспорта: внутри он завернулся бы в группу
        text = "".join(getattr(part, "text", "") for part in result.content)
        if result.is_error:
            raise _ToolIsError(f"инструмент {name} вернул ошибку: {text}")
        if isinstance(result.structured_content, dict):
            return result.structured_content
        try:
            data = json.loads(text)
        except ValueError:
            raise YooKassaBadReply(f"ответ {name} не JSON") from None
        if not isinstance(data, dict):
            raise YooKassaBadReply(f"ответ {name} не объект")
        return data

    async def _call(self, name: str, args: dict) -> dict:
        try:
            async with asyncio.timeout(YOOKASSA_TIMEOUT_S):
                data = await self._call_tool(name, args)
        except YooKassaError:
            raise
        except YooKassaUnavailable:
            raise
        except TRANSPORT_ERRORS as exc:
            raise YooKassaUnavailable(
                f"вызов {name} не удался: {self._safe(exc)}"
            ) from None
        except BaseExceptionGroup as group:
            matched, rest = group.split(TRANSPORT_ERRORS)
            if rest is not None or matched is None:
                raise
            leaf = _leaves(matched)[0]
            raise YooKassaUnavailable(
                f"вызов {name} не удался: {self._safe(leaf)}"
            ) from None
        if not isinstance(data, dict):
            raise YooKassaBadReply(f"ответ {name} не объект")
        return data

    async def _observed(
        self,
        name: str,
        args: dict,
        work: Callable[[], Awaitable[Any]],
        summary: Callable[[Any], str],
    ):
        """Вызов + запись в журнал после разбора ответа (и при сбое)."""
        try:
            result = await work()
        except (YooKassaError, YooKassaUnavailable) as exc:
            self._log(name, args, False, self._safe(exc))
            raise
        self._log(name, args, True, summary(result))
        return result

    # -- платежи --

    async def create_payment(self, amount: int, description: str) -> PaymentInfo:
        if type(amount) is not int or amount <= 0:
            raise CreateRejected("сумма должна быть целым числом копеек больше нуля")
        if (
            not isinstance(description, str)
            or not description
            or len(description) > MAX_DESCRIPTION
        ):
            raise CreateRejected(
                f"описание должно быть от 1 до {MAX_DESCRIPTION} символов"
            )
        args = {
            "amount": {"value": to_value(amount), "currency": "RUB"},
            "description": description,
        }

        async def work() -> PaymentInfo:
            try:
                raw = await self._call("create_payment", args)
            except _ToolIsError as exc:
                # после отправки общий is_error — исход неизвестен, а не «отклонено»
                raise YooKassaBadReply(str(exc)) from None
            return parse_payment(
                raw, default_amount=amount, default_description=description
            )

        return await self._observed(
            "create_payment", args, work, lambda p: f"ok id={p.id} status={p.status}"
        )

    async def get_payment(self, payment_id: str) -> PaymentInfo:
        args = {"id": payment_id}

        async def work() -> PaymentInfo:
            info = parse_payment(await self._call("get_payment", args))
            if info.id != payment_id:
                raise YooKassaError("ЮKassa ответила другим платежом")
            return info

        return await self._observed(
            "get_payment", args, work, lambda p: f"ok status={p.status}"
        )

    async def get_refund(self, refund_id: str) -> RefundInfo:
        args = {"id": refund_id}

        async def work() -> RefundInfo:
            info = parse_refund(await self._call("get_refund", args))
            if info.id != refund_id:
                raise YooKassaError("ЮKassa ответила другим возвратом")
            return info

        return await self._observed(
            "get_refund", args, work, lambda r: f"ok status={r.status}"
        )

    # -- списки --

    async def _list(
        self, tool: str, base_args: dict, parse: Callable[[object], Any]
    ) -> list:
        items: list = []
        skipped_ids: list[str] = []
        skipped = 0
        seen: set[str] = set()
        cursor: str | None = None
        started = _clock()
        pages = 0
        args = dict(base_args)
        try:
            while True:
                if _clock() - started > LIST_DEADLINE_S:
                    raise YooKassaListTooSlow("обход списка не уложился в срок")
                if pages >= MAX_PAGES:
                    raise YooKassaError("слишком много страниц в списке")
                args = dict(base_args)
                if cursor is not None:
                    args[ARG_CURSOR] = cursor
                page = await self._call(tool, args)
                pages += 1
                raw_items = page.get(LIST_FIELD)
                if not isinstance(raw_items, list):
                    raise YooKassaBadReply(f"в ответе нет поля {LIST_FIELD}")
                for raw in raw_items:
                    try:
                        items.append(parse(raw))
                    except YooKassaBadReply:
                        skipped += 1
                        if isinstance(raw, dict) and isinstance(raw.get("id"), str):
                            skipped_ids.append(raw["id"])
                nxt = page.get(CURSOR_FIELD)
                if nxt is None:
                    break
                if not isinstance(nxt, str) or not nxt or nxt in seen:
                    raise YooKassaError("курсор списка неверный или повторился")
                seen.add(nxt)
                cursor = nxt
        except (YooKassaError, YooKassaUnavailable) as exc:
            self._log(tool, base_args, False, self._safe(exc))
            raise
        self.last_skipped = skipped
        self.last_skipped_ids = skipped_ids
        self._log(
            tool, base_args, skipped == 0, f"записей {len(items)}, пропущено {skipped}"
        )
        return items

    def _since_args(self, since: datetime) -> dict:
        if since.tzinfo is None:
            raise ValueError("since должен быть с часовым поясом")
        return {
            ARG_SINCE: since.astimezone(UTC).strftime(DATE_FORMAT),
            "limit": PAGE_LIMIT,
        }

    async def get_payments_list(
        self, since: datetime, status: str | None = None
    ) -> list[PaymentInfo]:
        args = self._since_args(since)
        if status is not None:
            args["status"] = status
        return await self._list("get_payments_list", args, parse_payment)

    async def get_refunds_list(self, since: datetime) -> list[RefundInfo]:
        return await self._list(
            "get_refunds_list", self._since_args(since), parse_refund
        )


async def _demo() -> None:
    from rubl402.config import load_settings

    settings = load_settings()
    ledger = Ledger(settings.db_path)
    try:
        client = McpYooKassa(
            settings.yookassa_mcp_url, settings.yookassa_mcp_token, ledger, "manual"
        )
        info = await client.create_payment(10000, "Рубль-402: проверка")
        print(info.confirmation_url)
    finally:
        ledger.close()


if __name__ == "__main__":
    asyncio.run(_demo())
