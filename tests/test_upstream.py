import asyncio
from contextlib import asynccontextmanager

import pytest
import uvicorn
from mcp import types
from mcp.server import Server

from rubl402.upstream import McpUpstream, UpstreamError

TOKEN = "tok-seller"


def build_app(hang: asyncio.Event | None = None):
    async def list_tools(ctx, params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="search", description="Поиск", input_schema={"type": "object"}
                ),
                types.Tool(
                    name="pic", description="Картинка", input_schema={"type": "object"}
                ),
                types.Tool(
                    name="slow", description="Долго", input_schema={"type": "object"}
                ),
            ]
        )

    async def call_tool(ctx, params):
        if params.name == "search":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="нашёл")],
                structured_content={"n": 1},
            )
        if params.name == "pic":
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text="вот"),
                    types.ImageContent(
                        type="image", data="QQ==", mime_type="image/png"
                    ),
                ]
            )
        if params.name == "slow":
            await asyncio.Event().wait()
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="нет такого")], is_error=True
        )

    inner = Server(
        "seller", on_list_tools=list_tools, on_call_tool=call_tool
    ).streamable_http_app()

    async def app(scope, receive, send):
        given = dict(scope.get("headers", [])).get(b"authorization")
        if scope["type"] == "http" and given != f"Bearer {TOKEN}".encode():
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b"no"})
            return
        await inner(scope, receive, send)

    return app


@asynccontextmanager
async def seller():
    server = uvicorn.Server(
        uvicorn.Config(build_app(), host="127.0.0.1", port=0, log_level="warning")
    )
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


async def test_list_tools_and_call_through_real_mcp():
    async with seller() as url:
        up = McpUpstream(url, TOKEN, timeout=5)
        assert [t.name for t in await up.list_tools()] == ["search", "pic", "slow"]
        out = await up.call("search", {"q": "x"})
        assert (out.text, out.is_error, out.structured, out.parts) == (
            "нашёл",
            False,
            {"n": 1},
            [],
        )


async def test_non_text_parts_are_kept_as_dicts():
    async with seller() as url:
        out = await McpUpstream(url, TOKEN, timeout=5).call("pic", {})
        assert out.text == "вот"
        assert out.parts == [{"type": "image", "data": "QQ==", "mimeType": "image/png"}]


async def test_seller_tool_error_is_outcome_not_exception():
    async with seller() as url:
        out = await McpUpstream(url, TOKEN, timeout=5).call("nothing", {})
        assert out.is_error is True


async def test_wrong_token_becomes_upstream_error_without_token_in_text():
    async with seller() as url:
        with pytest.raises(UpstreamError) as info:
            await McpUpstream(url, "tok-wrong", timeout=5).call("search", {})
        assert "tok-wrong" not in str(info.value)


async def test_unreachable_seller_becomes_upstream_error():
    with pytest.raises(UpstreamError):
        await McpUpstream("http://127.0.0.1:1/mcp", None, timeout=2).list_tools()


async def test_cancellation_is_not_turned_into_upstream_error():
    async with seller() as url:
        task = asyncio.create_task(McpUpstream(url, TOKEN, timeout=5).call("slow", {}))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
