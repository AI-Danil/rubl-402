"""Клиент MCP ЮKassa: семь инструментов, которыми пользуются Кассир и Ревизор.

Формы ответов проверены на живом тестовом магазине (проба 6 декабря). Успех —
structuredContent; ошибка — isError и массив текстов [код, описание, параметр].
Менять только здесь.
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx2
from mcp import ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client

from rubl402.ledger import Ledger
from rubl402.money import to_kopecks, to_value

# httpx2 и httpcore на INFO пишут адрес запроса; токен бота живёт рядом.
for _name in ("httpx2", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

# --- форма ответов живого сервера -------------------------------------------
TOOL_PAYMENTS = "get_payments"  # не get_payments_list
TOOL_REFUNDS = "get_refunds"  # не get_refunds_list
ARG_SINCE = "created_at_gte"  # фильтр по дате создания
ARG_CURSOR = "next_cursor"  # курсор передаётся под тем же именем
LIST_FIELD = "items"  # поле со списком в ответе get_payments / get_refunds
CURSOR_FIELD = "next_cursor"  # курсор следующей страницы в ответе
URL_FIELD = "confirmation_url"  # плоско; запасной вариант — внутри "confirmation"
URL_PARENT = "confirmation"
INVOICE_URL_FIELD = "url"  # страница оплаты счёта
DATE_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"  # ISO 8601 с «Z»
# Коды ошибок живого сервера, после которых платёж или счёт точно не создан.
DEFINITE_REFUSALS = frozenset({"invalid_request", "forbidden"})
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
    # True — платёж тестового магазина; None — ЮKassa признак не прислала
    test: bool | None = None


@dataclass
class RefundInfo:
    id: str
    payment_id: str
    status: str
    amount: int


@dataclass
class InvoiceInfo:
    id: str
    status: str
    amount: int | None
    url: str | None
    payment_id: str | None  # из payment_details.id, появляется после оплаты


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


class ToolError(YooKassaError):
    """Инструмент вернул isError: content = [код, описание, параметр]."""

    def __init__(self, code: str, description: str = "", param: str | None = None):
        self.code = code
        self.description = description
        self.param = param
        super().__init__(f"{code}: {description}" + (f" ({param})" if param else ""))


class YooKassaForbidden(ToolError):
    """«forbidden»: например, get_refunds в тестовом магазине хакатона."""


class ReceiptRequired(CreateRejected):
    """Магазин требует чек, а передать его через MCP нельзя; платёж не создан."""

    def __init__(self, code: str, description: str = "", param: str | None = None):
        self.code = code
        self.description = description
        self.param = param
        super().__init__(f"{code}: {description}" + (f" ({param})" if param else ""))


class YooKassa(Protocol):
    async def create_payment(self, amount: int) -> PaymentInfo: ...
    async def get_payment(self, payment_id: str) -> PaymentInfo: ...
    async def create_invoice(
        self, amount: int, description: str, cart: list[dict], expires_at: datetime
    ) -> InvoiceInfo: ...
    async def get_invoice(self, invoice_id: str) -> InvoiceInfo: ...
    async def get_payments_list(
        self,
        since: datetime,
        status: str | None = None,
        *,
        until: datetime | None = None,
    ) -> list[PaymentInfo]: ...
    async def get_refund(self, refund_id: str) -> RefundInfo: ...
    async def get_refunds_list(
        self, since: datetime, *, until: datetime | None = None
    ) -> list[RefundInfo]: ...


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
    test = raw.get("test")
    if test is not None and not isinstance(test, bool):
        raise YooKassaBadReply("признак тестового платежа не да/нет")
    return PaymentInfo(
        id=_need_str(raw, "id"),
        status=_need_str(raw, "status"),
        amount=_read_amount(raw, default_amount),
        confirmation_url=_read_url(raw),
        description=description,
        test=test,
    )


def parse_invoice(raw: object) -> InvoiceInfo:
    """Счёт: id, status, url (+ amount); после оплаты — payment_details{id, status}."""
    if not isinstance(raw, dict):
        raise YooKassaBadReply("счёт в ответе не объект")
    amount = _read_amount(raw, None) if raw.get("amount") is not None else None
    url = raw.get(INVOICE_URL_FIELD)
    payment_id = None
    details = raw.get("payment_details")
    if details is not None:
        if not isinstance(details, dict):
            raise YooKassaBadReply("payment_details счёта не объект")
        payment_id = _need_str(details, "id")
    return InvoiceInfo(
        id=_need_str(raw, "id"),
        status=_need_str(raw, "status"),
        amount=amount,
        url=url if isinstance(url, str) and url.startswith("https://") else None,
        payment_id=payment_id,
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

    def _tool_error(self, parts: list[str]) -> ToolError:
        """isError: [код, описание, параметр]; токен вырезается, длина ограничена."""
        clean = [self._redact(p)[:_LOG_TEXT] for p in parts]
        code = clean[0] if clean else ""
        description = clean[1] if len(clean) > 1 else ""
        param = clean[2] if len(clean) > 2 else None
        kind = YooKassaForbidden if code == "forbidden" else ToolError
        return kind(code, description, param)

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
        parts = [getattr(part, "text", "") for part in result.content]
        if result.is_error:
            raise self._tool_error(parts)
        if isinstance(result.structured_content, dict):
            return result.structured_content
        text = "".join(parts)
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

    @staticmethod
    def _refusal(exc: ToolError) -> YooKassaError:
        """isError после отправки создания.

        Только коды живого сервера «invalid_request» и «forbidden» — отказ до
        создания (ЮKassa проверяет запрос раньше, чем создаёт объект). Любой
        другой код — исход неизвестен: объект мог появиться.
        """
        if exc.code in DEFINITE_REFUSALS:
            if exc.param == "receipt":
                return ReceiptRequired(exc.code, exc.description, exc.param)
            return CreateRejected(str(exc))
        return YooKassaBadReply(str(exc))

    async def create_payment(self, amount: int) -> PaymentInfo:
        # У живого create_payment аргумента description нет: только сумма.
        if type(amount) is not int or amount <= 0:
            raise CreateRejected("сумма должна быть целым числом копеек больше нуля")
        args = {"amount": {"value": to_value(amount), "currency": "RUB"}}

        async def work() -> PaymentInfo:
            try:
                raw = await self._call("create_payment", args)
            except ToolError as exc:
                raise self._refusal(exc) from None
            return parse_payment(raw, default_amount=amount)

        return await self._observed(
            "create_payment", args, work, lambda p: f"ok id={p.id} status={p.status}"
        )

    async def create_invoice(
        self, amount: int, description: str, cart: list[dict], expires_at: datetime
    ) -> InvoiceInfo:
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
        if expires_at.tzinfo is None:
            raise ValueError("expires_at должен быть с часовым поясом")
        if not isinstance(cart, list) or not cart:
            raise CreateRejected("корзина счёта пуста")
        items = []
        total = 0
        for item in cart:
            title, price, quantity = (
                item.get("description"),
                item.get("price"),
                item.get("quantity"),
            )
            if (
                not isinstance(title, str)
                or not title
                or len(title) > MAX_DESCRIPTION
                or type(price) is not int
                or price <= 0
                or type(quantity) is not int
                or quantity < 1
            ):
                raise CreateRejected("позиция корзины задана неверно")
            total += price * quantity
            items.append(
                {
                    "description": title,
                    "price": {"value": to_value(price), "currency": "RUB"},
                    "quantity": quantity,
                }
            )
        if total != amount:
            raise CreateRejected("сумма счёта не равна сумме корзины")
        args = {
            "amount": {"value": to_value(amount), "currency": "RUB"},
            "cart": items,
            "expires_at": expires_at.astimezone(UTC).strftime(DATE_FORMAT),
            "description": description,
        }

        async def work() -> InvoiceInfo:
            try:
                raw = await self._call("create_invoice", args)
            except ToolError as exc:
                raise self._refusal(exc) from None
            return parse_invoice(raw)

        # адрес оплаты в журнал вызовов не пишем
        return await self._observed(
            "create_invoice", args, work, lambda i: f"ok id={i.id} status={i.status}"
        )

    async def get_invoice(self, invoice_id: str) -> InvoiceInfo:
        args = {"id": invoice_id}

        async def work() -> InvoiceInfo:
            info = parse_invoice(await self._call("get_invoice", args))
            if info.id != invoice_id:
                raise YooKassaError("ЮKassa ответила другим счётом")
            return info

        return await self._observed(
            "get_invoice",
            args,
            work,
            lambda i: f"ok status={i.status} paid={i.payment_id is not None}",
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

    def _since_args(self, since: datetime, until: datetime | None) -> dict:
        if since.tzinfo is None:
            raise ValueError("since должен быть с часовым поясом")
        args = {
            ARG_SINCE: since.astimezone(UTC).strftime(DATE_FORMAT),
            "limit": PAGE_LIMIT,
        }
        if until is not None:
            if until.tzinfo is None or until < since:
                raise ValueError("Некорректная верхняя граница периода")
            # Формат сервера имеет точность до секунды. Верхнюю границу
            # округляем вверх, чтобы включить платёж внутри последней секунды.
            upper = until + timedelta(seconds=1) if until.microsecond else until
            args["created_at_lte"] = upper.astimezone(UTC).strftime(DATE_FORMAT)
        return args

    async def get_payments_list(
        self,
        since: datetime,
        status: str | None = None,
        *,
        until: datetime | None = None,
    ) -> list[PaymentInfo]:
        args = self._since_args(since, until)
        if status is not None:
            args["status"] = status
        return await self._list(TOOL_PAYMENTS, args, parse_payment)

    async def get_refunds_list(
        self, since: datetime, *, until: datetime | None = None
    ) -> list[RefundInfo]:
        return await self._list(
            TOOL_REFUNDS, self._since_args(since, until), parse_refund
        )


async def _demo() -> None:
    from rubl402.config import load_settings

    settings = load_settings()
    ledger = Ledger(settings.db_path)
    try:
        client = McpYooKassa(
            settings.yookassa_mcp_url, settings.yookassa_mcp_token, ledger, "manual"
        )
        info = await client.create_payment(10000)
        print(info.id, info.status)  # ссылку на оплату не печатаем
    finally:
        ledger.close()


if __name__ == "__main__":
    asyncio.run(_demo())
