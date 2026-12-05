"""Строгие заглушки. Заглушка не добрее настоящего сервера."""

import asyncio
import copy
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from rubl402.cashier import TopupResult
from rubl402.money import to_value
from rubl402.upstream import CallOutcome, ToolDef
from rubl402.yookassa import (
    CURSOR_FIELD,
    LIST_FIELD,
    MAX_DESCRIPTION,
    PaymentInfo,
    RefundInfo,
    YooKassaError,
    YooKassaUnavailable,
)


class FakeYooKassa:
    """Реализует протокол YooKassa; хранит платежи и возвраты, отдаёт копии."""

    def __init__(self) -> None:
        self.payments: dict[str, PaymentInfo] = {}
        self.refunds: dict[str, RefundInfo] = {}
        self.created_at: dict[str, datetime] = {}
        self.calls: dict[str, int] = {}
        self.down = False
        self.fail_create: Exception | None = None
        self.reply_id_override: str | None = None
        self.lose_create_reply = False  # платёж создан, ответ потерян
        self.fail_lists = False
        self.last_skipped = 0
        self.last_skipped_ids: list[str] = []
        self._hidden: set[str] = set()
        self._seq = 0

    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1
        if self.down:
            raise YooKassaUnavailable("заглушка недоступна")

    # -- протокол --

    async def create_payment(self, amount: int, description: str) -> PaymentInfo:
        self._count("create_payment")
        if type(amount) is not int or amount <= 0:
            raise ValueError("сумма платежа должна быть больше нуля")
        if (
            not isinstance(description, str)
            or not description
            or len(description) > MAX_DESCRIPTION
        ):
            raise ValueError("описание платежа: от 1 до 128 символов")
        if self.fail_create is not None:
            raise self.fail_create
        self._seq += 1
        payment_id = f"pay-{self._seq}"
        info = PaymentInfo(
            payment_id, "pending", amount, f"https://pay.test/{payment_id}", description
        )
        self.payments[payment_id] = info
        self.created_at[payment_id] = datetime.now(UTC)
        if self.lose_create_reply:
            raise YooKassaUnavailable("ответ на создание потерян")
        return replace(info)

    async def get_payment(self, payment_id: str) -> PaymentInfo:
        self._count("get_payment")
        if payment_id not in self.payments:
            raise YooKassaError("платёж не найден")
        info = replace(self.payments[payment_id])
        if self.reply_id_override is not None:
            info.id = self.reply_id_override
        return info

    async def get_payments_list(
        self, since: datetime, status: str | None = None
    ) -> list[PaymentInfo]:
        self._count("get_payments_list")
        if self.fail_lists:
            raise YooKassaUnavailable("список недоступен")
        result: list[PaymentInfo] = []
        cursor = None
        while True:
            page = self.page("payments", since, status, limit=100, cursor=cursor)
            result.extend(self._payment_from_raw(raw) for raw in page[LIST_FIELD])
            cursor = page[CURSOR_FIELD]
            if cursor is None:
                break
        self.last_skipped, self.last_skipped_ids = 0, []
        return result

    async def get_refund(self, refund_id: str) -> RefundInfo:
        self._count("get_refund")
        if refund_id not in self.refunds:
            raise YooKassaError("возврат не найден")
        return replace(self.refunds[refund_id])

    async def get_refunds_list(self, since: datetime) -> list[RefundInfo]:
        self._count("get_refunds_list")
        if self.fail_lists:
            raise YooKassaUnavailable("список недоступен")
        result: list[RefundInfo] = []
        cursor = None
        while True:
            page = self.page("refunds", since, None, limit=100, cursor=cursor)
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
        refund_id = f"ref-{self._seq}"
        self.refunds[refund_id] = RefundInfo(refund_id, payment_id, status, amount)
        self.created_at[refund_id] = datetime.now(UTC)
        return refund_id

    # -- представление «как у сервера» (для поддельного MCP-сервера) --

    def _raw_payment(self, payment_id: str) -> dict:
        info = self.payments[payment_id]
        raw = {
            "id": info.id,
            "status": info.status,
            "amount": {"value": to_value(info.amount), "currency": "RUB"},
            "description": info.description,
            "created_at": self.created_at[payment_id].isoformat(),
        }
        if info.confirmation_url:
            raw["confirmation_url"] = info.confirmation_url
        return copy.deepcopy(raw)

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
