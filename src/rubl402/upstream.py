"""Клиент к MCP-серверу продавца."""

import asyncio
from dataclasses import dataclass, field
from typing import Protocol

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import PaginatedRequestParams, TextContent

_LOG_TEXT = 200
MAX_LIST_PAGES = 100


class UpstreamError(Exception):
    """Продавец недоступен или ответил не по протоколу: исход вызова неизвестен."""


@dataclass
class ToolDef:
    name: str
    description: str | None
    input_schema: dict


@dataclass
class CallOutcome:
    text: str
    is_error: bool
    structured: dict | None = None
    # нетекстовые части MCP (image, audio, resource, resource_link) как есть
    parts: list[dict] = field(default_factory=list)
    # служебные данные шлюза для поля _meta ответа MCP; продавец их не задаёт
    meta: dict | None = None


class Upstream(Protocol):
    async def list_tools(self) -> list[ToolDef]: ...

    async def call(self, name: str, arguments: dict) -> CallOutcome: ...


class McpUpstream:
    def __init__(
        self,
        url: str,
        token: str | None,
        *,
        timeout: float,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = url
        self._token = token or None
        self._timeout = timeout
        # свой транспорт нужен только форме демо-стенда: он закрепляет адрес
        # подключения; со своим транспортом httpx2 не читает прокси из окружения
        self._transport = transport

    def _safe(self, exc: BaseException) -> str:
        text = f"{type(exc).__name__}: {exc}"
        if self._token:
            text = text.replace(self._token, "***")
        return text[:_LOG_TEXT]

    async def _session_run(self, work):
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        endpoint = httpx2.URL(self._url)

        async def check_target(request):
            # SDK может самостоятельно следовать перенаправлению на другой путь.
            if request.url != endpoint:
                raise UpstreamError("Изменился адрес запроса к продавцу")

        failure: Exception | None = None
        result = None
        try:
            async with (
                httpx2.AsyncClient(
                    headers=headers,
                    timeout=httpx2.Timeout(self._timeout),
                    # токен продавца не должен уйти на чужой адрес по перенаправлению
                    follow_redirects=False,
                    transport=self._transport,
                    event_hooks={"request": [check_target]},
                ) as http,
                streamable_http_client(url=self._url, http_client=http) as (
                    read,
                    write,
                ),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                result = await work(session)
        except Exception as exc:
            # отмена внутри группы исключений — это отмена, а не сбой продавца
            if (
                isinstance(exc, BaseExceptionGroup)
                and exc.split(asyncio.CancelledError)[0] is not None
            ):
                raise
            failure = exc
        if failure is not None:
            raise UpstreamError(self._safe(failure)) from None
        return result

    async def list_tools(self) -> list[ToolDef]:
        async def work(session: ClientSession) -> list[ToolDef]:
            tools: list[ToolDef] = []
            cursor: str | None = None
            for _ in range(MAX_LIST_PAGES):
                params = PaginatedRequestParams(cursor=cursor) if cursor else None
                page = await session.list_tools(params=params)
                tools += [
                    ToolDef(t.name, t.description, dict(t.input_schema))
                    for t in page.tools
                ]
                cursor = page.next_cursor
                if not cursor:
                    return tools
            raise UpstreamError("список инструментов продавца не кончается")

        return await self._session_run(work)

    async def call(self, name: str, arguments: dict) -> CallOutcome:
        result = await self._session_run(lambda s: s.call_tool(name, arguments))
        texts: list[str] = []
        parts: list[dict] = []
        for block in result.content:
            if isinstance(block, TextContent):
                texts.append(block.text)
            else:
                parts.append(
                    block.model_dump(mode="json", by_alias=True, exclude_none=True)
                )
        structured = (
            result.structured_content
            if isinstance(result.structured_content, dict)
            else None
        )
        return CallOutcome("\n".join(texts), bool(result.is_error), structured, parts)
