"""Заглушка MCP-сервера ЮKassa: семь инструментов поверх FakeYooKassa.

Строгий, как живой: отвергает лишние аргументы и неверный токен; успех —
structuredContent и тот же JSON текстом; ошибка — isError и массив текстов
[код, описание, параметр].
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import uvicorn
from mcp import types
from mcp.server import Server, ServerRequestContext

from rubl402.demo.yookassa_stub import FakeYooKassa
from rubl402.money import to_kopecks
from rubl402.yookassa import (
    ARG_CURSOR,
    ARG_SINCE,
    DATE_FORMAT,
    TOOL_PAYMENTS,
    TOOL_REFUNDS,
    ReceiptRequired,
    ToolError,
    YooKassaError,
    YooKassaUnavailable,
)

_STRING = {"type": "string"}
_SCHEMAS: dict[str, dict] = {
    "create_payment": {"amount": {"type": "object"}},
    "get_payment": {"id": _STRING},
    "create_invoice": {
        "amount": {"type": "object"},
        "cart": {"type": "array"},
        "expires_at": _STRING,
        "description": _STRING,
    },
    "get_invoice": {"id": _STRING},
    TOOL_PAYMENTS: {
        ARG_SINCE: _STRING,
        "created_at_lte": _STRING,
        "status": _STRING,
        "limit": {"type": "integer"},
        ARG_CURSOR: _STRING,
    },
    "get_refund": {"id": _STRING},
    TOOL_REFUNDS: {
        ARG_SINCE: _STRING,
        "created_at_lte": _STRING,
        "status": _STRING,
        "limit": {"type": "integer"},
        ARG_CURSOR: _STRING,
    },
}


def _ok(data: dict) -> types.CallToolResult:
    return types.CallToolResult(
        content=[
            types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))
        ],
        structured_content=data,
        is_error=False,
    )


def _error(
    code: str, description: str, param: str | None = None
) -> types.CallToolResult:
    texts = [code, description] + ([param] if param else [])
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=t) for t in texts],
        is_error=True,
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
            return _error("invalid_request", f"неизвестный инструмент {name}")
        extra = set(args) - set(allowed)
        if extra:
            return _error("invalid_request", f"лишние аргументы: {sorted(extra)}")
        try:
            return _ok(await _dispatch(fake, name, args))
        except (ToolError, ReceiptRequired) as exc:
            return _error(exc.code, exc.description, exc.param)
        except (ValueError, KeyError) as exc:
            return _error("invalid_request", f"{type(exc).__name__}: {exc}")
        except (YooKassaError, YooKassaUnavailable) as exc:
            # платёж мог быть создан, а ответ потерян: код не из отказов до создания
            return _error("internal_error", f"{type(exc).__name__}: {exc}")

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
        info = await fake.create_payment(to_kopecks(args["amount"]["value"]))
        return fake._raw_payment(info.id)
    if name == "get_payment":
        info = await fake.get_payment(args["id"])
        raw = fake._raw_payment(args["id"])
        raw["id"] = info.id
        return raw
    if name == "create_invoice":
        cart = [
            {
                "description": item["description"],
                "price": to_kopecks(item["price"]["value"]),
                "quantity": item["quantity"],
            }
            for item in args["cart"]
        ]
        expires = datetime.strptime(args["expires_at"], DATE_FORMAT).replace(tzinfo=UTC)
        info = await fake.create_invoice(
            to_kopecks(args["amount"]["value"]),
            args.get("description", ""),
            cart,
            expires,
        )
        return fake._raw_invoice(info.id)
    if name == "get_invoice":
        info = await fake.get_invoice(args["id"])
        return fake._raw_invoice(info.id)
    if name == "get_refund":
        await fake.get_refund(args["id"])
        return fake._raw_refund(args["id"])
    kind = "payments" if name == TOOL_PAYMENTS else "refunds"
    await (fake.get_payments_list if kind == "payments" else fake.get_refunds_list)(
        datetime.now(UTC)
    )  # счётчики, down/forbidden/fail_lists — по общему правилу заглушки
    since = datetime.strptime(args[ARG_SINCE], DATE_FORMAT).replace(tzinfo=UTC)
    return fake.page(
        kind,
        since,
        args.get("status"),
        limit=args.get("limit", 10),
        cursor=args.get(ARG_CURSOR),
        until=datetime.strptime(args["created_at_lte"], DATE_FORMAT).replace(tzinfo=UTC)
        if "created_at_lte" in args
        else None,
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
