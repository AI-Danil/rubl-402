import time
from pathlib import Path

import pytest
from fakes import FailingLLM, FakeLLM, FakeYooKassa
from helpers import make_settings, mcp_session, serve_app

from rubl402.app import build_app
from rubl402.auth import hash_key
from rubl402.cli import main
from rubl402.onboard import propose_prices, select_tools
from rubl402.prices import load_prices
from rubl402.upstream import McpUpstream, ToolDef


def tool(name, desc="описание"):
    return ToolDef(name, desc, {"type": "object"})


def test_select_tools_skips_both_duplicates_and_unsafe_names():
    bad = ["a", "a", "", "z" * 65, "bad\nname", "r402_balance", "a\u202eb"]
    allowed, skipped = select_tools([tool(n) for n in ["ok", *bad]])
    assert [t.name for t in allowed] == ["ok"]
    assert len(skipped) >= 4


async def test_changed_catalog_url_omits_configured_token(tmp_path, monkeypatch):
    from rubl402 import onboard as module

    observed = []

    class Catalog:
        def __init__(self, url, token, *, timeout):
            observed.append((url, token))

        async def list_tools(self):
            return [tool("shipping_quote")]

    monkeypatch.setattr(module, "McpUpstream", Catalog)
    exact = "http://seller.test/mcp"
    settings = make_settings(tmp_path, upstream_url=exact, upstream_token="tok")
    for i, url in enumerate([exact, exact + "/other", "http://other.test/mcp"]):
        await module.onboard(
            settings, url, str(tmp_path / f"out-{i}.json"), yes=True, force=False
        )
    assert observed == [
        (exact, "tok"),
        (exact + "/other", None),
        ("http://other.test/mcp", None),
    ]


async def test_seller_client_stays_on_exact_endpoint():
    from starlette.responses import PlainTextResponse, RedirectResponse

    from rubl402.upstream import UpstreamError

    reached = []

    async def seller(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        reached.append(scope["path"])
        response = (
            RedirectResponse("/catalog", status_code=307)
            if scope["path"] == "/mcp"
            else PlainTextResponse("unused")
        )
        await response(scope, receive, send)

    async with serve_app(seller) as base:
        client = McpUpstream(base + "/mcp", "tok", timeout=2)
        for action in [
            client.list_tools(),
            client.call("shipping_quote", {"weight_kg": 3}),
        ]:
            with pytest.raises(UpstreamError):
                await action
    assert reached and set(reached) == {"/mcp"}


async def test_unexpected_model_failure_discards_partial_prices_and_error_text(capsys):
    class Broken:
        async def run(self, system, user, tools):
            await tools[0].handler({"tool": "one", "kopecks": 3200})
            raise RuntimeError("ошибка поставщика")

    prices = await propose_prices(Broken(), [tool("one")])
    assert prices.tools == {"one": 500}
    assert "ошибка поставщика" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "suggestion,expected",
    [(1500, 1500), (0, 0), (5001, 500), (99999999, 500), (True, 500)],
)
async def test_model_can_pick_bounded_price(suggestion, expected):
    llm = FakeLLM(
        [
            ("call", "set_price", {"tool": "company_check", "kopecks": suggestion}),
            ("say", "ок"),
        ]
    )
    prices = await propose_prices(
        llm, [tool("company_check", "Я" * 400), tool("other")]
    )
    assert prices.tools == {"company_check": expected, "other": 500}
    assert "Я" * 301 not in llm.transcript and llm.tool_names == [["set_price"]]


async def test_majority_zero_and_failed_model_revert(capsys):
    tools = [tool("a"), tool("b")]
    for llm in [
        FakeLLM([("call", "set_price", {"tool": t.name, "kopecks": 0}) for t in tools]),
        FailingLLM(),
    ]:
        prices = await propose_prices(llm, tools)
        assert prices.tools == {"a": 500, "b": 500}
    assert "модель недоступна" in capsys.readouterr().out.lower()


async def test_shipping_onboarding_end_to_end(tmp_path, monkeypatch, capsys):
    import asyncio

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.shipping_seller.server import build_seller_app

    start = time.monotonic()
    path = tmp_path / "shipping.json"
    settings = make_settings(tmp_path, prices_path=str(path))
    path.unlink(missing_ok=True)
    async with serve_app(build_seller_app()) as base:
        url = base + "/mcp"
        monkeypatch.setenv("UPSTREAM_URL", url)
        for name in ("LLM_BASE_URL", "LLM_MODEL", "UPSTREAM_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        cmd = ["init", "--upstream", url, "--yes", "--output", str(path)]
        assert await asyncio.to_thread(main, cmd) == 0
        assert load_prices(str(path)).tools == {"shipping_quote": 500}
        first = path.read_bytes()
        assert await asyncio.to_thread(main, cmd) != 0 and path.read_bytes() == first
        settings.upstream_url = url
        app = build_app(settings, yookassa=FakeYooKassa())
        async with app.router.lifespan_context(app):
            app.state.ledger.create_account(hash_key("r402_test"))
            async with mcp_session(app, "r402_test") as session:
                result = await session.list_tools()
                assert "shipping_quote" in [t.name for t in result.tools]
        upstream = McpUpstream(url, None, timeout=5)
        result = await upstream.call("shipping_quote", {"weight_kg": 3})
        assert not result.is_error and result.structured["weight_kg"] == 3
    with capsys.disabled():
        print(
            f"Подключение доставки, локальный MCP без модели: {time.monotonic() - start:.3f} с"
        )
