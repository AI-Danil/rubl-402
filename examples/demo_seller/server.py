"""Пример платного сервера продавца: два инструмента.

`ping` бесплатный, `company_check` платный (цены — в prices.json рядом).
Справка вымышленная: сервер ничего не ищет и ни к чему не подключается.
Запуск: uv run python examples/demo_seller/server.py (порт — переменная PORT).
Токен доступа, если нужен, читается из переменной DEMO_SELLER_TOKEN.
"""

import hashlib
import hmac
import os
import re

import uvicorn
from mcp import types
from mcp.server import Server, ServerRequestContext

_INN = re.compile(r"[0-9]{10}|[0-9]{12}")
_NAMES = ["Вектор", "Северный путь", "Нева-Трейд", "Полярис", "Балтика-Сервис"]
_FORMS = ["ООО", "АО"]

TOOLS = [
    types.Tool(
        name="ping",
        description="Проверка связи. Бесплатно.",
        input_schema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="company_check",
        description="Справка о компании по ИНН (вымышленные данные для примера).",
        input_schema={
            "type": "object",
            "properties": {
                "inn": {"type": "string", "description": "ИНН, 10 или 12 цифр"}
            },
            "required": ["inn"],
        },
    ),
]


def company_report(inn: str) -> dict:
    """Вымышленная справка; одинаковый ИНН даёт одинаковый ответ."""
    digest = hashlib.sha256(inn.encode()).digest()
    return {
        "inn": inn,
        "name": f"{_FORMS[digest[0] % 2]} «{_NAMES[digest[1] % len(_NAMES)]}»",
        "status": "действует" if digest[2] % 5 else "в процессе ликвидации",
        "registered_year": 2005 + digest[3] % 20,
        "employees": 5 + digest[4] % 200,
        "note": "вымышленные данные для демонстрации",
    }


async def on_list_tools(ctx: ServerRequestContext, params) -> types.ListToolsResult:
    return types.ListToolsResult(tools=TOOLS)


async def on_call_tool(
    ctx: ServerRequestContext, params: types.CallToolRequestParams
) -> types.CallToolResult:
    args = params.arguments or {}
    if params.name == "ping":
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="pong")]
        )
    if params.name == "company_check":
        inn = args.get("inn")
        if not isinstance(inn, str) or not _INN.fullmatch(inn):
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text="inn: нужно 10 или 12 цифр")
                ],
                is_error=True,
            )
        report = company_report(inn)
        text = (
            f"{report['name']}, ИНН {inn}: {report['status']}, "
            f"зарегистрирована в {report['registered_year']} году, "
            f"сотрудников {report['employees']} (данные вымышленные)"
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content=report,
        )
    return types.CallToolResult(
        content=[
            types.TextContent(type="text", text=f"неизвестный инструмент {params.name}")
        ],
        is_error=True,
    )


def build_seller_app(token: str | None = None):
    server = Server(
        "demo-seller", on_list_tools=on_list_tools, on_call_tool=on_call_tool
    )
    inner = server.streamable_http_app(stateless_http=True)
    if not token:
        return inner

    async def guarded(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            got = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            if not hmac.compare_digest(got, f"Bearer {token}"):
                await send(
                    {"type": "http.response.start", "status": 401, "headers": []}
                )
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await inner(scope, receive, send)

    return guarded


def main() -> None:
    port = int(os.environ.get("PORT", "9000"))
    app = build_seller_app(os.environ.get("DEMO_SELLER_TOKEN") or None)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
