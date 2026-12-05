"""Ограниченный цикл вызова инструментов через API chat/completions."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

import httpx2

REQUEST_TIMEOUT_S = 30
LLM_RUN_TIMEOUT_S = 60
MAX_CALLS_PER_STEP = 4


class LLMUnavailable(Exception):
    """Поставщик не смог завершить запрос в заданных пределах."""


class ToolAbort(Exception):
    """Дальнейшие вызовы модели запрещены. Причина доступна вызывающему коду."""


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], Awaitable[str]]


class LLM(Protocol):
    async def run(
        self,
        system: str,
        user: str,
        tools: list[ToolSpec],
        max_steps: int = 6,
        *,
        on_tool_error: Callable[[str, BaseException], None] | None = None,
    ) -> str: ...


class OpenAICompatLLM:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        extra_headers: dict[str, str],
        *,
        http_client: httpx2.AsyncClient | None = None,
        extra_body: dict | None = None,
        on_response: Callable[[dict], None] | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model = model
        self._headers = httpx2.Headers()
        if api_key:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._headers.update(extra_headers)
        self._extra = dict(extra_body or {})
        self._on_response = on_response
        self._client = (
            http_client
            if http_client is not None
            else httpx2.AsyncClient(follow_redirects=False)
        )
        self.usage = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "requests": 0,
            "missing": 0,
        }

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _reply(self, messages: list, specs: list) -> dict:
        body = {**self._extra, "model": self._model, "messages": messages}
        if specs:
            body["tools"] = specs
        response = await self._client.post(
            self._url, headers=self._headers, json=body, timeout=REQUEST_TIMEOUT_S
        )
        response.raise_for_status()
        data = response.json()
        self.usage["requests"] += 1
        usage = data.get("usage")
        fields = ("prompt_tokens", "completion_tokens", "total_tokens")
        has_usage = isinstance(usage, dict) and all(
            type(usage.get(k)) is int and usage[k] >= 0 for k in fields
        )
        if has_usage:
            for k in fields:
                self.usage[k] += usage[k]
        else:
            self.usage["missing"] += 1
        choice = data["choices"][0]
        if self._on_response is not None:
            names = [
                call["function"]["name"]
                for call in choice["message"].get("tool_calls") or []
            ]
            safe_usage = {k: usage[k] for k in fields} if has_usage else None
            self._on_response({"usage": safe_usage, "tools": names})
        if choice.get("finish_reason") in ("length", "content_filter"):
            raise LLMUnavailable("Модель не завершила ответ")
        return choice["message"]

    async def run(
        self,
        system: str,
        user: str,
        tools: list[ToolSpec],
        max_steps: int = 6,
        *,
        on_tool_error: Callable[[str, BaseException], None] | None = None,
    ) -> str:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        known = {t.name: t for t in tools}
        specs = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]
        seen: set[str] = set()
        try:
            async with asyncio.timeout(LLM_RUN_TIMEOUT_S):
                for _ in range(max_steps):
                    reply = await self._reply(messages, specs)
                    calls = reply.get("tool_calls") or []
                    content = reply.get("content")
                    if not calls:
                        if not isinstance(content, str):
                            raise LLMUnavailable("Нет ответа модели")
                        return content
                    assistant = {
                        "role": "assistant",
                        "content": content,
                        "tool_calls": [],
                    }
                    if isinstance(reply.get("reasoning_content"), str):
                        assistant["reasoning_content"] = reply["reasoning_content"]
                    messages.append(assistant)
                    for index, call in enumerate(calls):
                        call_id, name = call["id"], call["function"]["name"]
                        if (
                            not isinstance(call_id, str)
                            or not call_id
                            or call_id in seen
                        ):
                            raise LLMUnavailable("Некорректный идентификатор вызова")
                        seen.add(call_id)
                        raw = call["function"].get("arguments")
                        try:
                            args = json.loads(raw.strip() or "{}")
                            if not isinstance(args, dict):
                                raise TypeError
                        except (AttributeError, TypeError, ValueError):
                            args = None
                        function = {
                            "name": name,
                            "arguments": json.dumps(args or {}, ensure_ascii=False),
                        }
                        assistant["tool_calls"].append(
                            {"id": call_id, "type": "function", "function": function}
                        )
                        if index >= MAX_CALLS_PER_STEP:
                            result = "Пропущено: предел вызовов за шаг"
                        elif args is None or name not in known:
                            result = "Неверные аргументы или неизвестный инструмент"
                        else:
                            try:
                                result = await known[name].handler(args)
                            except ToolAbort:
                                raise
                            except Exception as exc:  # noqa: BLE001 - подробности только в локальный журнал
                                if on_tool_error is not None:
                                    on_tool_error(name, exc)
                                result = "Не получилось"
                        messages.append(
                            {"role": "tool", "tool_call_id": call_id, "content": result}
                        )
        except (
            httpx2.HTTPError,
            TimeoutError,
            TypeError,
            KeyError,
            ValueError,
            AttributeError,
            IndexError,
        ):
            raise LLMUnavailable("Модель временно недоступна") from None
        raise LLMUnavailable("Исчерпано число шагов модели")
