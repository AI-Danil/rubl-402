"""Поддельный MCP-сервер ЮKassa: пять инструментов поверх FakeYooKassa.page.

Строгий, как настоящий: отвергает лишние аргументы и неверный токен.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import uvicorn
from fakes import FakeYooKassa
from mcp import types
from mcp.server import Server, ServerRequestContext

from rubl402.money import to_kopecks
from rubl402.yookassa import (
    ARG_CURSOR,
    ARG_SINCE,
    DATE_FORMAT,
    YooKassaError,
    YooKassaUnavailable,
)

_STRING = {"type": "string"}
_SCHEMAS: dict[str, dict] = {
    "create_payment": {"amount": {"type": "object"}, "description": _STRING},
    "get_payment": {"id": _STRING},
    "get_payments_list": {
        ARG_SINCE: _STRING,
        "status": _STRING,
        "limit": {"type": "integer"},
        ARG_CURSOR: _STRING,
    },
    "get_refund": {"id": _STRING},
    "get_refunds_list": {
        ARG_SINCE: _STRING,
        "status": _STRING,
        "limit": {"type": "integer"},
        ARG_CURSOR: _STRING,
    },
}


def _text(data: object, *, error: bool = False) -> types.CallToolResult:
    body = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    structured = data if isinstance(data, dict) else None
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=body)],
        structured_content=structured,
        is_error=error,
    )


def build_app(fake: FakeYooKassa, token: str):
    async def list_tools(ctx: ServerRequestContext, params) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=name,
                    description=name,
                    input_schema={
                        "type": "object",
                        "properties": props,
                        "additionalProperties": False,
                    },
                )
                for name, props in _SCHEMAS.items()
            ]
        )

    async def call_tool(
        ctx: ServerRequestContext, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        name, args = params.name, dict(params.arguments or {})
        allowed = _SCHEMAS.get(name)
        if allowed is None:
            return _text(f"неизвестный инструмент {name}", error=True)
        extra = set(args) - set(allowed)
        if extra:
            return _text(f"лишние аргументы: {sorted(extra)}", error=True)
        try:
            return _text(await _dispatch(fake, name, args))
        except (YooKassaError, YooKassaUnavailable, ValueError, KeyError) as exc:
            return _text(f"{type(exc).__name__}: {exc}", error=True)

    server = Server("fake-yookassa", on_list_tools=list_tools, on_call_tool=call_tool)
    inner = server.streamable_http_app()

    async def app(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            if headers.get(b"authorization") != f"Bearer {token}".encode():
                await send(
                    {"type": "http.response.start", "status": 401, "headers": []}
                )
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await inner(scope, receive, send)

    return app


async def _dispatch(fake: FakeYooKassa, name: str, args: dict) -> dict:
    if name == "create_payment":
        amount = args["amount"]
        info = await fake.create_payment(
            to_kopecks(amount["value"]), args["description"]
        )
        return fake._raw_payment(info.id)
    if name == "get_payment":
        info = await fake.get_payment(args["id"])
        raw = fake._raw_payment(args["id"])
        raw["id"] = info.id
        return raw
    if name == "get_refund":
        await fake.get_refund(args["id"])
        return fake._raw_refund(args["id"])
    kind = "payments" if name == "get_payments_list" else "refunds"
    fake.calls[name] = fake.calls.get(name, 0) + 1
    if fake.down or fake.fail_lists:
        raise YooKassaUnavailable("список недоступен")
    since = datetime.strptime(args[ARG_SINCE], DATE_FORMAT).replace(tzinfo=UTC)
    return fake.page(
        kind,
        since,
        args.get("status"),
        limit=args.get("limit", 10),
        cursor=args.get(ARG_CURSOR),
    )


@asynccontextmanager
async def running_server(
    fake: FakeYooKassa, token: str = "tok-test"
) -> AsyncIterator[str]:
    config = uvicorn.Config(
        build_app(fake, token), host="127.0.0.1", port=0, log_level="warning"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        async with asyncio.timeout(10):
            await task
