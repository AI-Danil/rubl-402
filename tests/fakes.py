"""Строгие заглушки. Заглушка не добрее настоящего сервера."""

import asyncio
from collections.abc import Callable

from rubl402.cashier import TopupResult
from rubl402.demo.yookassa_stub import FakeYooKassa  # noqa: F401 - тесты берут её отсюда
from rubl402.upstream import CallOutcome, ToolDef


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
