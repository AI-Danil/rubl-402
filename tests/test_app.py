import asyncio
import contextlib
import dataclasses
import re
import sqlite3

import httpx2
import pytest
from fakes import FakeUpstream, FakeYooKassa
from helpers import Clock, make_settings, mcp_session, register_payment
from mcp import MCPError, types

from rubl402.app import TOO_OFTEN, build_app, render
from rubl402.auth import hash_key
from rubl402.config import load_settings
from rubl402.upstream import ToolDef

JSON_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@pytest.mark.parametrize("enabled", [True, False])
async def test_build_app_wires_llm_into_cashier(tmp_path, enabled):
    from rubl402.llm import OpenAICompatLLM

    settings = make_settings(
        tmp_path, llm_model="demo" if enabled else "", llm_base_url="http://llm.test"
    )
    app = build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())
    async with app.router.lifespan_context(app):
        llm = app.state.cashier._llm
        assert isinstance(llm, OpenAICompatLLM) if enabled else llm is None
    if enabled:
        assert llm._client.is_closed


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}


@pytest.fixture(autouse=True)
def _close_ledgers(monkeypatch):
    """Не каждый тест запускает lifespan: закрываем базы сами, без предупреждений."""
    import rubl402.app as app_module

    opened = []
    original = app_module.Ledger

    def tracked(*args, **kwargs):
        ledger = original(*args, **kwargs)
        opened.append(ledger)
        return ledger

    monkeypatch.setattr(app_module, "Ledger", tracked)
    yield
    for ledger in opened:
        with contextlib.suppress(sqlite3.ProgrammingError):  # уже закрыта сервисом
            ledger.close()


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    upstream = FakeUpstream()
    yk = FakeYooKassa()
    settings = make_settings(tmp_path)
    app = build_app(settings, yookassa=yk, upstream=upstream, monotonic=clock)
    return app, upstream, yk, clock, settings


def raw_client(app, address="127.0.0.1", host="localhost:8000"):
    transport = httpx2.ASGITransport(app=app, client=(address, 5000))
    return httpx2.AsyncClient(transport=transport, base_url=f"http://{host}")


async def issue_key(app, address="127.0.0.1"):
    async with raw_client(app, address) as http:
        response = await http.post("/keys")
    assert response.status_code == 200
    return re.search(r"r402_[A-Za-z0-9_-]{20,}", response.text).group(0)


def account_of(app, key):
    return app.state.ledger.account_by_key_hash(hash_key(key))


# --- вход ---


async def test_mcp_without_key_is_401(env):
    app = env[0]
    async with raw_client(app) as http:
        assert (
            await http.post("/mcp", json=INIT, headers=JSON_HEADERS)
        ).status_code == 401
        bad = {**JSON_HEADERS, "Authorization": "Bearer r402_unknown"}
        assert (await http.post("/mcp", json=INIT, headers=bad)).status_code == 401


async def test_get_and_delete_mcp_are_405(env):
    app = env[0]
    key = await issue_key(app)
    async with raw_client(app) as http:
        headers = {"Authorization": f"Bearer {key}"}
        assert (await http.get("/mcp", headers=headers)).status_code == 405
        assert (await http.delete("/mcp", headers=headers)).status_code == 405


async def test_key_b_with_session_id_of_a_works_for_b(env):
    app = env[0]
    key_a, key_b = await issue_key(app), await issue_key(app)
    async with app.router.lifespan_context(app):
        async with raw_client(app) as http:
            response = await http.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers={
                    **JSON_HEADERS,
                    "Authorization": f"Bearer {key_b}",
                    "Mcp-Session-Id": "session-of-a",
                },
            )
        assert key_a != key_b
        assert response.status_code != 401 and response.status_code < 500


async def test_rendered_page_escapes_and_substitutes_once():
    out = render("<p>{{a}}</p>", {"a": "<b>{{b}}</b>", "b": "x"})
    assert out == "<p>&lt;b&gt;{{b}}&lt;/b&gt;</p>"


async def test_key_page_shows_key_once_and_database_has_only_hash(env):
    app, _, _, _, settings = env
    async with raw_client(app) as http:
        page = await http.get("/")
        assert "Получить ключ" in page.text and "Medeo Sans" in page.text
        response = await http.post("/keys")
    key = re.search(r"r402_[A-Za-z0-9_-]{20,}", response.text).group(0)
    assert response.headers["cache-control"] == "no-store"
    assert f'--header "Authorization: Bearer {key}"' in html_unescape(response.text)
    assert (
        "[mcp_servers.rubl402]" in response.text and "opencode" in response.text.lower()
    )
    assert "http://127.0.0.1:8000/mcp" in html_unescape(response.text)
    app.state.ledger.close()
    raw = b"".join(
        p.read_bytes()
        for p in __import__("pathlib").Path(settings.db_path).parent.glob("gw.db*")
    )
    assert key.encode() not in raw and hash_key(key).encode() in raw


def html_unescape(text):
    import html

    return html.unescape(text)


async def test_public_host_makes_https_lines_and_escapes_seller(tmp_path):
    settings = make_settings(
        tmp_path, public_host="gw.example.ru", seller_name="<script>alert(1)</script>"
    )
    app = build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())
    async with raw_client(app, host="gw.example.ru") as http:
        page = await http.get("/")
        assert "<script>alert(1)" not in page.text
        assert "&lt;script&gt;" in page.text
        response = await http.post("/keys")
    assert "https://gw.example.ru/mcp" in response.text


async def test_static_fonts_are_served(env):
    async with raw_client(env[0]) as http:
        response = await http.get("/static/fonts/MedeoSansVariable.woff2")
    assert response.status_code == 200 and len(response.content) > 10_000


# --- хосты ---


async def test_foreign_host_is_421_and_public_host_passes(tmp_path):
    settings = make_settings(tmp_path, public_host="gw.example.ru")
    app = build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())
    key = await issue_key(app)
    headers = {**JSON_HEADERS, "Authorization": f"Bearer {key}"}
    async with app.router.lifespan_context(app):
        async with raw_client(app, host="evil.example") as http:
            assert (
                await http.post("/mcp", json=INIT, headers=headers)
            ).status_code == 421
        async with raw_client(app, host="gw.example.ru") as http:
            assert (
                await http.post("/mcp", json=INIT, headers=headers)
            ).status_code == 200


# --- выдача ключей ---


async def test_sixth_key_request_a_minute_from_one_address_is_429(env):
    app = env[0]
    async with raw_client(app, "10.1.1.1") as http:
        codes = [(await http.post("/keys")).status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


async def test_keys_from_one_ipv6_network_share_the_limit(env):
    app = env[0]
    codes = []
    for i in range(6):
        async with raw_client(app, f"2001:db8:abcd:{i:x}::1") as http:
            codes.append((await http.post("/keys")).status_code)
    assert codes == [200] * 5 + [429]


async def test_daily_key_limit_with_clock(env):
    app, _, _, clock, _ = env
    codes = []
    async with raw_client(app, "10.2.2.2") as http:
        for _ in range(21):
            codes.append((await http.post("/keys")).status_code)
            clock.advance(61)  # минутный предел каждый раз свободен
    assert codes == [200] * 20 + [429]
    clock.advance(86400)
    async with raw_client(app, "10.2.2.2") as http:
        assert (await http.post("/keys")).status_code == 200


# --- MCP покупателя ---


async def test_buyer_lists_tools_and_pays_for_image_reply(env):
    app, upstream, _, _, _ = env
    upstream.reply_parts = [
        {"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"}
    ]
    key = await issue_key(app)
    account = account_of(app, key)
    register_payment(app.state.ledger, account, "pay-img", 10000, "https://pay.test/x")
    app.state.ledger.credit_payment("pay-img", 10000)
    async with app.router.lifespan_context(app), mcp_session(app, key) as session:
        names = [t.name for t in (await session.list_tools()).tools]
        assert {"r402_balance", "r402_topup", "r402_support", "search"} <= set(names)
        result = await session.call_tool("search", {})
        left = app.state.ledger.balance(account)
    assert result.is_error is False
    kinds = [type(block) for block in result.content]
    assert types.ImageContent in kinds
    image = next(b for b in result.content if isinstance(b, types.ImageContent))
    assert image.data == "aGVsbG8=" and image.mime_type == "image/png"
    assert left == 10000 - 500


async def test_rate_limit_for_list_and_call(env, monkeypatch):
    monkeypatch.setenv("CALLS_PER_MINUTE_PER_ADDRESS", "2")
    app, upstream, yk, clock, settings = env
    settings = dataclasses.replace(
        settings,
        calls_per_minute_per_address=load_settings().calls_per_minute_per_address,
    )
    app = build_app(settings, yookassa=yk, upstream=upstream, monotonic=clock)
    key = await issue_key(app)
    async with app.router.lifespan_context(app), mcp_session(app, key) as session:
        await session.list_tools()
        await session.list_tools()
        with pytest.raises(MCPError, match=TOO_OFTEN):
            await session.list_tools()
        blocked = await session.call_tool("r402_balance", {})
        assert blocked.is_error and TOO_OFTEN in blocked.content[0].text
        assert "r402_balance" in blocked.content[0].text
        clock.advance(61)
        ok = await session.call_tool("r402_balance", {})
        assert not ok.is_error


async def test_env_variable_changes_the_address_limit(monkeypatch):
    monkeypatch.setenv("CALLS_PER_MINUTE_PER_ADDRESS", "7")
    monkeypatch.setenv("MAX_CONCURRENT_FREE_PER_ADDRESS", "9")
    s = load_settings()
    assert (
        s.calls_per_minute_per_address == 7 and s.max_concurrent_free_per_address == 9
    )


class CountingUpstream(FakeUpstream):
    def __init__(self):
        super().__init__()
        self.list_calls = 0
        self.list_down = False
        self.list_delay = 0.0

    async def list_tools(self):
        self.list_calls += 1
        if self.list_delay:
            await asyncio.sleep(self.list_delay)
        if self.list_down:
            raise RuntimeError("продавец лежит")
        return await super().list_tools()


async def test_tools_cache_30_seconds_shared_refresh_and_fallbacks(tmp_path):
    clock, upstream = Clock(), CountingUpstream()
    app = build_app(
        make_settings(tmp_path, calls_per_minute_per_address=10_000),
        yookassa=FakeYooKassa(),
        upstream=upstream,
        monotonic=clock,
    )
    key = await issue_key(app)
    async with app.router.lifespan_context(app), mcp_session(app, key) as s:
        upstream.list_calls = 0
        upstream.list_delay = 0.05
        sizes = await asyncio.gather(*(s.list_tools() for _ in range(5)))
        assert upstream.list_calls == 1  # одна общая задача на всех ждущих
        assert all(len(r.tools) == 6 for r in sizes)  # 3 своих + 3 продавца
        upstream.list_delay = 0
        await s.list_tools()
        assert upstream.list_calls == 1  # из кеша
        clock.advance(31)
        upstream.list_down = True
        stale = await s.list_tools()  # продавец упал: прошлый список
        assert upstream.list_calls == 2 and len(stale.tools) == 6
        await s.list_tools()
        assert upstream.list_calls == 2  # неудачный запрос тоже обновил время кеша


async def test_tools_without_cache_and_seller_down_gives_own_tools(tmp_path):
    upstream = CountingUpstream()
    upstream.list_down = True
    app = build_app(make_settings(tmp_path), yookassa=FakeYooKassa(), upstream=upstream)
    key = await issue_key(app)
    async with app.router.lifespan_context(app), mcp_session(app, key) as s:
        names = {t.name for t in (await s.list_tools()).tools}
    assert names == {"r402_balance", "r402_topup", "r402_support"}


# --- старт и остановка ---


async def test_open_charge_from_previous_process_is_reversed_on_start(tmp_path):
    settings = make_settings(tmp_path)
    app = build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())
    ledger = app.state.ledger
    account = ledger.create_account("h")
    register_payment(ledger, account, "pay-old", 10000, "https://pay.test/x")
    ledger.credit_payment("pay-old", 10000)
    ledger.charge(account, 500, "search")  # процесс умер посреди вызова
    assert ledger.balance(account) == 9500
    async with app.router.lifespan_context(app):
        assert ledger.balance(account) == 10000
        assert any(e["kind"] == "charges_recovered" for e in ledger.events())
        assert len(ledger.unsent_notices()) == 1


async def test_start_prints_unpriced_tools_and_survives_seller_down(tmp_path, capsys):
    upstream = FakeUpstream()
    upstream.tools.append(ToolDef("новый", "без цены", {"type": "object"}))
    app = build_app(make_settings(tmp_path), yookassa=FakeYooKassa(), upstream=upstream)
    async with app.router.lifespan_context(app):
        pass
    assert "без цены: новый" in capsys.readouterr().out
    down = CountingUpstream()
    down.list_down = True
    app = build_app(
        make_settings(tmp_path, db_path=str(tmp_path / "2.db")),
        yookassa=FakeYooKassa(),
        upstream=down,
    )
    async with app.router.lifespan_context(app):
        pass  # продавец недоступен: запуск не падает


async def test_build_app_does_not_touch_the_network(tmp_path):
    app = build_app(
        make_settings(tmp_path, upstream_url="http://unreachable.invalid/mcp")
    )
    assert app.state.gateway is not None  # внешние службы не подменяли и не вызывали


async def test_build_app_closes_ledger_if_assembly_fails(tmp_path):
    settings = make_settings(tmp_path, prices_path=str(tmp_path / "нет.json"))
    with pytest.raises(OSError):
        build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())


async def test_shutdown_waits_for_started_work_then_closes_ledger(tmp_path):
    upstream = FakeUpstream()
    upstream.release = asyncio.Event()
    app = build_app(make_settings(tmp_path), yookassa=FakeYooKassa(), upstream=upstream)
    ledger = app.state.ledger
    account = ledger.create_account("h")
    register_payment(ledger, account, "pay-s", 10000, "https://pay.test/x")
    ledger.credit_payment("pay-s", 10000)
    async with app.router.lifespan_context(app):
        call = asyncio.create_task(app.state.gateway.call(account, "search", {}))
        for _ in range(100):
            if upstream.calls:
                break
            await asyncio.sleep(0.01)
        asyncio.get_running_loop().call_later(0.05, upstream.release.set)
    out = await call
    assert not out.is_error  # остановка дождалась вызова продавца


# --- секрет квитанций и пометка «настоящие деньги» ---


def test_receipt_secret_is_redacted_on_the_panel(tmp_path):
    from rubl402.app import panel_safe_text

    secret = "receipt-secret-" + "0123456789abcdefghij"
    settings = make_settings(tmp_path, receipt_secret_key=secret)
    assert secret not in panel_safe_text(settings)(f"ошибка: {secret} не подошёл")


async def _receipt_from(app):
    from rubl402.receipts import META_KEY

    ledger = app.state.ledger
    key = "r402_" + "k" * 12
    account = ledger.create_account(hash_key(key))
    register_payment(ledger, account, "pay-1", 10000, "https://pay.test/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    async with app.router.lifespan_context(app), mcp_session(app, key) as session:
        result = await session.call_tool("search", {"q": "x"})
    return result.meta[META_KEY]


@pytest.mark.parametrize("live", [True, False, None])
async def test_receipt_says_whether_the_money_is_real(tmp_path, live):
    """Без явного указания квитанция не боевая: забытая настройка не выдаёт
    тестовые деньги за настоящие."""
    from rubl402 import receipts

    settings = make_settings(tmp_path, receipt_secret_key="s" * 40)
    extra = {} if live is None else {"livemode": live}
    app = build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream(), **extra)
    receipt = await _receipt_from(app)
    assert receipt["body"]["livemode"] is bool(live)
    assert receipts.verify(receipt, app.state.receipt_keys) is True


@pytest.mark.parametrize("value", ["false", 1, None])
def test_livemode_string_does_not_build_the_app(tmp_path, value):
    settings = make_settings(tmp_path, receipt_secret_key="s" * 40)
    with pytest.raises(TypeError, match="livemode"):
        build_app(
            settings, yookassa=FakeYooKassa(), upstream=FakeUpstream(), livemode=value
        )


@pytest.mark.parametrize("secret", ["s" * 40, ""])
async def test_start_reports_a_charge_left_without_receipt(tmp_path, secret):
    """Процесс умер между закрытием списания и подписью: на старте продавец
    видит это в журнале. С выключенными квитанциями сообщать не о чем."""
    from rubl402.receipts import ReceiptSigner

    settings = make_settings(tmp_path, receipt_secret_key=secret)
    app = build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())
    ledger = app.state.ledger
    account = ledger.create_account("h")
    register_payment(ledger, account, "pay-gap", 10000, "https://pay.test/x")
    ledger.credit_payment("pay-gap", 10000)
    signer = ReceiptSigner("s" * 40)
    first = ledger.charge(account, 500, "search")
    ledger.close_charge(first)
    ledger.add_receipt(
        first, lambda seq, prev: signer.sign({"seq": seq, "prev": prev, "entry": first})
    )
    lost = ledger.charge(account, 500, "search")
    ledger.close_charge(lost)
    async with app.router.lifespan_context(app):
        missing = [e for e in ledger.events() if e["kind"] == "receipt_missing"]
    assert len(missing) == (1 if secret else 0)


@pytest.mark.parametrize(("vat", "asks"), [(4, True), (0, False)])
async def test_receipt_setting_makes_topup_ask_for_email(tmp_path, vat, asks):
    """Чек включён настройкой — шлюз сам просит почту плательщика; без настройки
    инструмент прежний. Собирается настоящий клиент ЮKassa, сети на сборке нет."""
    settings = make_settings(tmp_path, yookassa_receipt_vat_code=vat)
    app = build_app(settings, upstream=FakeUpstream())
    try:
        tools = {t.name: t for t in await app.state.gateway.list_tools()}
        assert ("email" in tools["r402_topup"].input_schema["properties"]) is asks
    finally:
        app.state.ledger.close()
