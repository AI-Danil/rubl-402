"""Строгие заглушки. Заглушка не добрее настоящего сервера."""

import asyncio
import copy
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from rubl402.cashier import TopupResult
from rubl402.money import to_value
from rubl402.upstream import CallOutcome, ToolDef
from rubl402.yookassa import (
    CURSOR_FIELD,
    LIST_FIELD,
    MAX_DESCRIPTION,
    InvoiceInfo,
    PaymentInfo,
    ReceiptRequired,
    RefundInfo,
    ToolError,
    YooKassaBadReply,
    YooKassaForbidden,
    YooKassaUnavailable,
)


def _uuid_like(seq: int) -> str:
    """36 знаков, как идентификатор платежа живого сервера."""
    return f"{seq:08d}-000f-5000-8000-1db1a0a0a0a0"


class FakeYooKassa:
    """Реализует протокол YooKassa; хранит платежи, счета и возвраты, отдаёт копии.

    Включаемые флаги повторяют тестовый магазин хакатона (по умолчанию выключены):
    receipt_required — create_payment отказывает «Receipt is missing or illegal»;
    refunds_forbidden — get_refund(s) отвечают «forbidden».
    """

    def __init__(self) -> None:
        self.payments: dict[str, PaymentInfo] = {}
        self.refunds: dict[str, RefundInfo] = {}
        self.invoices: dict[str, InvoiceInfo] = {}
        self.invoice_amounts: dict[str, int] = {}
        self.created_at: dict[str, datetime] = {}
        self.calls: dict[str, int] = {}
        self.down = False
        self.fail_create: Exception | None = None
        self.reply_id_override: str | None = None
        self.lose_create_reply = False  # платёж или счёт создан, ответ потерян
        self.fail_lists = False
        self.receipt_required = False
        self.refunds_forbidden = False
        self.create_delay = 0.0  # секунд до ответа create_payment / create_invoice
        self.on_get_payment: Callable[[], None] | None = None
        self.omit_url = False  # ответ создания без ссылки на оплату
        self.invoice_requests: list[dict] = []  # что реально ушло в create_invoice
        self.last_skipped = 0
        self.last_skipped_ids: list[str] = []
        self._hidden: set[str] = set()
        self.currencies = {}
        self.raise_on_get_payment = {}
        self.fail_get_refund = set()
        self.get_refund_payment_override = {}
        self.refunds_list_override = None
        self._seq = 0

    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1
        if self.down:
            raise YooKassaUnavailable("заглушка недоступна")

    # -- протокол --

    async def create_payment(self, amount: int) -> PaymentInfo:
        self._count("create_payment")
        if type(amount) is not int or amount <= 0:
            raise ValueError("сумма платежа должна быть больше нуля")
        if self.receipt_required:
            raise ReceiptRequired(
                "invalid_request", "Receipt is missing or illegal", "receipt"
            )
        if self.create_delay:
            await asyncio.sleep(self.create_delay)
        if self.fail_create is not None:
            raise self.fail_create
        self._seq += 1
        payment_id = _uuid_like(self._seq)
        url = None if self.omit_url else f"https://pay.test/{payment_id}"
        info = PaymentInfo(payment_id, "pending", amount, url, "")
        self.payments[payment_id] = info
        self.created_at[payment_id] = datetime.now(UTC)
        if self.lose_create_reply:
            raise YooKassaUnavailable("ответ на создание потерян")
        return replace(info)

    async def get_payment(self, payment_id: str) -> PaymentInfo:
        self._count("get_payment")
        if payment_id in self.raise_on_get_payment:
            raise self.raise_on_get_payment[payment_id]
        if self.currencies.get(payment_id, "RUB") != "RUB":
            raise YooKassaBadReply("Чужая валюта")
        if self.on_get_payment is not None:
            self.on_get_payment()
        if payment_id not in self.payments:
            raise ToolError("not_found", "Incorrect payment_id", "payment_id")
        info = replace(self.payments[payment_id])
        if self.reply_id_override is not None:
            info.id = self.reply_id_override
        return info

    async def create_invoice(
        self, amount: int, description: str, cart: list[dict], expires_at: datetime
    ) -> InvoiceInfo:
        self._count("create_invoice")
        if type(amount) is not int or amount <= 0:
            raise ValueError("сумма счёта должна быть больше нуля")
        if (
            not isinstance(description, str)
            or not description
            or len(description) > MAX_DESCRIPTION
        ):
            raise ValueError("описание счёта: от 1 до 128 символов")
        if expires_at.tzinfo is None:
            raise ValueError("expires_at должен быть с часовым поясом")
        if not cart or sum(i["price"] * i["quantity"] for i in cart) != amount:
            raise ValueError("корзина не сходится с суммой счёта")
        if self.create_delay:
            await asyncio.sleep(self.create_delay)
        if self.fail_create is not None:
            raise self.fail_create
        self._seq += 1
        invoice_id = f"in-{_uuid_like(self._seq)}"
        self.invoice_requests.append(
            {
                "amount": amount,
                "description": description,
                "cart": copy.deepcopy(cart),
                "expires_at": expires_at,
            }
        )
        info = InvoiceInfo(
            invoice_id, "pending", amount, f"https://pay.test/{invoice_id}", None
        )
        self.invoices[invoice_id] = info
        self.invoice_amounts[invoice_id] = amount
        self.created_at[invoice_id] = datetime.now(UTC)
        if self.lose_create_reply:
            raise YooKassaUnavailable("ответ на создание потерян")
        return replace(info)

    async def get_invoice(self, invoice_id: str) -> InvoiceInfo:
        self._count("get_invoice")
        if invoice_id not in self.invoices:
            raise ToolError("not_found", "Incorrect invoice_id", "invoice_id")
        return replace(self.invoices[invoice_id])

    async def get_payments_list(
        self,
        since: datetime,
        status: str | None = None,
        *,
        until: datetime | None = None,
    ) -> list[PaymentInfo]:
        self._count("get_payments")
        if self.fail_lists:
            raise YooKassaUnavailable("список недоступен")
        result: list[PaymentInfo] = []
        cursor = None
        while True:
            page = self.page(
                "payments", since, status, limit=100, cursor=cursor, until=until
            )
            for raw in page[LIST_FIELD]:
                if raw["amount"]["currency"] == "RUB":
                    result.append(self._payment_from_raw(raw))
            cursor = page[CURSOR_FIELD]
            if cursor is None:
                break
        if self.refunds_list_override is None:
            self.last_skipped, self.last_skipped_ids = 0, []
        return result

    async def get_refund(self, refund_id: str) -> RefundInfo:
        self._count("get_refund")
        if refund_id in self.fail_get_refund:
            raise YooKassaUnavailable("нет связи")
        if self.refunds_forbidden:
            raise YooKassaForbidden("forbidden", "Transaction forbidden")
        if refund_id not in self.refunds:
            raise ToolError("not_found", "Incorrect refund_id", "refund_id")
        info = replace(self.refunds[refund_id])
        info.payment_id = self.get_refund_payment_override.get(
            refund_id, info.payment_id
        )
        return info

    async def get_refunds_list(
        self, since: datetime, *, until: datetime | None = None
    ) -> list[RefundInfo]:
        self._count("get_refunds")
        if self.refunds_list_override is not None:
            return list(self.refunds_list_override)
        if self.refunds_forbidden:
            raise YooKassaForbidden("forbidden", "Transaction forbidden")
        if self.fail_lists:
            raise YooKassaUnavailable("список недоступен")
        result: list[RefundInfo] = []
        cursor = None
        while True:
            page = self.page(
                "refunds", since, None, limit=100, cursor=cursor, until=until
            )
            result.extend(self._refund_from_raw(raw) for raw in page[LIST_FIELD])
            cursor = page[CURSOR_FIELD]
            if cursor is None:
                break
        self.last_skipped, self.last_skipped_ids = 0, []
        return result

    # -- как у настоящего сервера: страницы --

    def page(
        self,
        kind: str,
        since: datetime,
        status: str | None,
        *,
        limit: int,
        cursor: str | None,
        until: datetime | None = None,
    ) -> dict:
        if kind not in ("payments", "refunds"):
            raise ValueError("kind: payments или refunds")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit должен быть от 1 до 100")
        if since.tzinfo is None:
            raise ValueError("since должен быть с часовым поясом")
        store = self.payments if kind == "payments" else self.refunds
        rows = sorted(
            (
                (self.created_at[key], key)
                for key in store
                if key not in self._hidden
                and self.created_at[key] >= since
                and (until is None or self.created_at[key] <= until)
                and (status is None or store[key].status == status)
            ),
        )
        offset = 0
        if cursor is not None:
            if (
                not isinstance(cursor, str)
                or not cursor.startswith("c")
                or not cursor[1:].isdigit()
            ):
                raise ValueError("неверный курсор")
            offset = int(cursor[1:])
        chunk = rows[offset : offset + limit]
        raw = self._raw_payment if kind == "payments" else self._raw_refund
        next_cursor = f"c{offset + limit}" if offset + limit < len(rows) else None
        return {LIST_FIELD: [raw(key) for _, key in chunk], CURSOR_FIELD: next_cursor}

    def forget_in_lists(self, payment_id: str) -> None:
        self._hidden.add(payment_id)

    def add_payment(self, id, status, amount, description, currency="RUB"):
        self.payments[id] = PaymentInfo(id, status, amount, None, description)
        self.created_at[id] = datetime.now(UTC)
        self.currencies[id] = currency

    def age_payment(self, payment_id, *, hours=0, days=0):
        self.created_at[payment_id] -= timedelta(days=days, hours=hours)

    def age_refund(self, refund_id, *, days=0):
        self.created_at[refund_id] -= timedelta(days=days)

    # -- действия «человека» --

    def pay(self, payment_id: str, amount: int | None = None) -> None:
        info = self.payments[payment_id]
        if info.status != "pending":
            raise ValueError(f"платёж в статусе {info.status}: оплатить нельзя")
        info.status = "succeeded"
        if amount is not None:
            info.amount = amount

    def cancel(self, payment_id: str) -> None:
        info = self.payments[payment_id]
        if info.status != "pending":
            raise ValueError(f"платёж в статусе {info.status}: отменить нельзя")
        info.status = "canceled"

    def pay_invoice(self, invoice_id: str, amount: int | None = None) -> str:
        """Человек оплатил счёт: появляется платёж, у счёта — payment_details."""
        inv = self.invoices[invoice_id]
        if inv.status != "pending":
            raise ValueError(f"счёт в статусе {inv.status}: оплатить нельзя")
        self._seq += 1
        payment_id = _uuid_like(self._seq)
        paid = self.invoice_amounts[invoice_id] if amount is None else amount
        self.payments[payment_id] = PaymentInfo(
            payment_id, "succeeded", paid, None, "Заказ"
        )
        self.created_at[payment_id] = datetime.now(UTC)
        inv.status = "succeeded"
        inv.payment_id = payment_id
        return payment_id

    def cancel_invoice(self, invoice_id: str) -> None:
        if invoice_id not in self.invoices:
            raise ValueError("нет такого счёта")
        inv = self.invoices[invoice_id]
        if inv.status != "pending":
            raise ValueError(f"счёт в статусе {inv.status}: отменить нельзя")
        inv.status = "canceled"

    def refund(self, payment_id: str, amount: int, status: str = "succeeded") -> str:
        info = self.payments[payment_id]
        if info.status != "succeeded":
            raise ValueError("возврат по неоплаченному платежу")
        if type(amount) is not int or amount <= 0:
            raise ValueError("сумма возврата должна быть больше нуля")
        already = sum(
            r.amount
            for r in self.refunds.values()
            if r.payment_id == payment_id and r.status != "canceled"
        )
        if already + amount > info.amount:
            raise ValueError("возврат больше остатка платежа")
        self._seq += 1
        refund_id = _uuid_like(self._seq)
        self.refunds[refund_id] = RefundInfo(refund_id, payment_id, status, amount)
        self.created_at[refund_id] = datetime.now(UTC)
        return refund_id

    # -- представление «как у сервера» (для поддельного MCP-сервера) --

    def _raw_payment(self, payment_id: str) -> dict:
        info = self.payments[payment_id]
        raw = {
            "id": info.id,
            "status": info.status,
            "amount": {
                "value": to_value(info.amount),
                "currency": self.currencies.get(payment_id, "RUB"),
            },
            "description": info.description,
            "created_at": self.created_at[payment_id].isoformat(),
        }
        if info.confirmation_url:
            raw["confirmation_url"] = info.confirmation_url
        return copy.deepcopy(raw)

    def _raw_invoice(self, invoice_id: str) -> dict:
        """Форма живого ответа: id, status, amount, url, description, expires_at."""
        info = self.invoices[invoice_id]
        raw: dict = {
            "id": info.id,
            "status": info.status,
            "amount": {
                "value": to_value(self.invoice_amounts[invoice_id]),
                "currency": "RUB",
            },
            "url": info.url,
            "description": "счёт",
            "expires_at": self.created_at[invoice_id].isoformat(),
        }
        if info.payment_id is not None:
            raw["payment_details"] = {
                "id": info.payment_id,
                "status": self.payments[info.payment_id].status,
            }
        return raw

    def _raw_refund(self, refund_id: str) -> dict:
        info = self.refunds[refund_id]
        return {
            "id": info.id,
            "payment_id": info.payment_id,
            "status": info.status,
            "amount": {"value": to_value(info.amount), "currency": "RUB"},
            "created_at": self.created_at[refund_id].isoformat(),
        }

    @staticmethod
    def _payment_from_raw(raw: dict) -> PaymentInfo:
        from rubl402.yookassa import parse_payment

        return parse_payment(raw)

    @staticmethod
    def _refund_from_raw(raw: dict) -> RefundInfo:
        from rubl402.yookassa import parse_refund

        return parse_refund(raw)


class FakeUpstream:
    """Сервер продавца: строгий к имени и аргументам, как настоящий."""

    def __init__(self) -> None:
        self.tools = [
            ToolDef("search", "Поиск", {"type": "object"}),
            ToolDef("company_check", "Проверка компании", {"type": "object"}),
            ToolDef("ping", "Проверка связи", {"type": "object"}),
        ]
        self.calls: list[tuple[str, dict]] = []
        self.fail_next = False  # продавец отвечает is_error
        self.raise_next: BaseException | None = None  # вызов падает исключением
        self.hang = False
        self.release: asyncio.Event | None = None
        self.on_call: Callable[[], None] | None = None
        self.reply_text = "результат"
        self.reply_parts: list[dict] = []
        self.reply_structured: dict | None = None

    async def list_tools(self) -> list[ToolDef]:
        return list(self.tools)

    async def call(self, name: str, arguments: dict) -> CallOutcome:
        if not isinstance(arguments, dict):
            raise TypeError("arguments должен быть словарём")
        if name not in {t.name for t in self.tools}:
            return CallOutcome(f"неизвестный инструмент {name}", True)
        self.calls.append((name, arguments))
        if self.on_call is not None:
            self.on_call()
        if self.hang:
            await asyncio.Event().wait()
        if self.release is not None:
            await self.release.wait()
        if self.raise_next is not None:
            exc, self.raise_next = self.raise_next, None
            raise exc
        if self.fail_next:
            self.fail_next = False
            return CallOutcome("сбой у продавца", True)
        return CallOutcome(
            self.reply_text,
            False,
            structured=self.reply_structured,
            parts=list(self.reply_parts),
        )


class StubCashier:
    """Заглушка Кассира для шлюза: записывает вызовы, исходы задаются полями."""

    def __init__(self) -> None:
        self.settle_result = "none"
        self.settle_raises: BaseException | None = None
        self.on_settle: Callable[[], None] | None = None
        self.topup_result: TopupResult | None = TopupResult(
            "pay-new", "https://pay/new", 30000, "Платёж на 300 ₽ создан."
        )
        self.topup_raises: BaseException | None = None
        self.support_reply = "Ответ поддержки"
        self.support_raises: BaseException | None = None
        self.calls: list[tuple] = []

    async def settle_pending(
        self, account_id: int, *, source: str | None = None
    ) -> str:
        self.calls.append(("settle_pending", account_id, source))
        if self.settle_raises is not None:
            raise self.settle_raises
        if self.on_settle is not None:
            self.on_settle()
        return self.settle_result

    async def topup(
        self,
        account_id: int,
        request: str,
        *,
        source: str | None = None,
        needed: int = 0,
    ) -> TopupResult:
        self.calls.append(("topup", account_id, request, source, needed))
        if self.topup_raises is not None:
            raise self.topup_raises
        assert self.topup_result is not None
        return self.topup_result

    async def support(
        self, account_id: int, message: str, *, source: str | None = None
    ) -> str:
        self.calls.append(("support", account_id, message, source))
        if self.support_raises is not None:
            raise self.support_raises
        return self.support_reply


class FakeNotifier:
    def __init__(self):
        self.messages = []
        self.approvals = []
        self.fail = False

    async def notify(self, text):
        if self.fail:
            raise RuntimeError("сбой доставки")
        self.messages.append(text)

    async def request_approval(self, approval_id, text):
        if self.fail:
            raise RuntimeError("сбой доставки")
        self.approvals.append((approval_id, text))


class FakeLLM:
    def __init__(self, script: list[tuple]):
        self.script = script
        self.calls = self.runs = 0
        self.transcript = ""
        self.tool_names = []

    async def run(self, system, user, tools, max_steps=6, *, on_tool_error=None):
        from rubl402.llm import ToolAbort

        available = {tool.name: tool.handler for tool in tools}
        self.tool_names.append(list(available))
        self.transcript += f"{system}\n{user}\n"
        self.runs += 1
        for step in self.script[:max_steps]:
            self.calls += 1
            if step[0] == "say":
                return step[1]
            _, name, args = step
            try:
                reply = await available[name](args)
            except ToolAbort:
                raise
            except Exception as exc:  # noqa: BLE001 - повторяет поведение клиента модели
                if on_tool_error is not None:
                    on_tool_error(name, exc)
                reply = "Не получилось"
            self.transcript += reply + "\n"
        return ""


class FailingLLM:
    async def run(self, *args, **kwargs):
        from rubl402.llm import LLMUnavailable

        raise LLMUnavailable("Модель недоступна")
