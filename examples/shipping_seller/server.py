"""MCP-сервер учебного калькулятора доставки. PORT=9001 uv run python examples/shipping_seller/server.py."""

import os

import uvicorn
from mcp import types
from mcp.server import Server

BASE_RUB = 250
PER_KG_RUB = 40

TOOL = types.Tool(
    name="shipping_quote",
    description="Учебный расчёт стоимости доставки по весу посылки",
    input_schema={
        "type": "object",
        "properties": {"weight_kg": {"type": "integer", "minimum": 1, "maximum": 1000}},
        "required": ["weight_kg"],
        "additionalProperties": False,
    },
)


async def list_tools(ctx, params):
    return types.ListToolsResult(tools=[TOOL])


async def call_tool(ctx, params):
    args = params.arguments or {}
    weight = args.get("weight_kg")
    if (
        params.name != TOOL.name
        or set(args) != {"weight_kg"}
        or type(weight) is not int
        or not 1 <= weight <= 1000
    ):
        return types.CallToolResult(
            is_error=True,
            content=[
                types.TextContent(type="text", text="Укажите целый вес от 1 до 1000 кг")
            ],
        )
    amount = BASE_RUB + PER_KG_RUB * weight
    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text=f"Доставка {weight} кг стоит {amount} ₽"
            )
        ],
        structured_content={"weight_kg": weight, "amount_rub": amount},
    )


def build_seller_app():
    return Server(
        "shipping-seller", on_list_tools=list_tools, on_call_tool=call_tool
    ).streamable_http_app(stateless_http=True)


if __name__ == "__main__":
    uvicorn.run(
        build_seller_app(),
        host="127.0.0.1",
        port=int(os.environ.get("PORT", "9001")),
        log_level="warning",
    )
