"""Форма «Подключить свой сервер»: чужой адрес читается только безопасно."""

import asyncio
import ipaddress
import socket
from contextlib import asynccontextmanager

import httpx2
import pytest
from fakes import FakeLLM
from helpers import serve_app
from httpcore2 import AsyncNetworkBackend
from httpcore2._backends.auto import AutoBackend
from starlette.responses import PlainTextResponse, RedirectResponse, Response

from rubl402.demo import probe as probe_module
from rubl402.demo import stand as demo_stand
from rubl402.demo.probe import (
    MAX_BYTES,
    MSG_CONNECT,
    MSG_FORBIDDEN,
    MSG_NOT_MCP,
    MSG_TOO_LARGE,
    MSG_URL,
    PinnedBackend,
    ProbeError,
    Target,
    _State,
    ip_allowed,
    probe_catalog,
)
from rubl402.demo.stand import DemoStand, LlmConfig
from rubl402.prices import default_prices

PUBLIC_IP = "93.184.216.34"  # документационный пример публичного адреса
SAFE_MESSAGES = {MSG_URL, MSG_FORBIDDEN, MSG_CONNECT, MSG_NOT_MCP, MSG_TOO_LARGE}


class ToLocal(AsyncNetworkBackend):
    """Вместо настоящей сети: записывает, куда просили, и идёт на локальный порт."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.asked: list[str] = []
        self._real = AutoBackend()

    async def connect_tcp(self, host, port, *args, **kwargs):
        self.asked.append(host)
        return await self._real.connect_tcp("127.0.0.1", self.port, *args, **kwargs)

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


def fixed(*ips):
    calls = []

    async def resolver(host, port):
        calls.append(host)
        return list(ips)

    resolver.calls = calls
    return resolver


def raw_app(handler):
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        await handler(scope, receive, send)

    return app


def port_of(base: str) -> int:
    return int(base.rsplit(":", 1)[1])


@pytest.fixture
def shipping_app(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.shipping_seller.server import build_seller_app

    return build_seller_app()


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.5.5.5",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "169.254.1.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "192.0.2.1",
        "198.18.0.1",
        "::1",
        "::",
        "fe80::1",
        "fd00::1",
        "fd00:ec2::254",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
        "2001::1",
        "::1.2.3.4",
    ],
)
def test_forbidden_addresses_are_not_allowed(address):
    assert not ip_allowed(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", [PUBLIC_IP, "8.8.8.8", "2606:4700::1111"])
def test_public_addresses_are_allowed(address):
    assert ip_allowed(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "raw",
    [
        "",
        None,
        5,
        "ftp://example.test/mcp",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "//example.test/mcp",
        "example.test/mcp",
        "https://user:pass@example.test/mcp",
        "https://user@example.test/mcp",
        "https://example.test/mcp#frag",
        "https://example.test/mcp with space",
        "https://example.test/\nmcp",
        "https://example.test/" + "a" * 300,
    ],
)
async def test_bad_url_shapes_are_refused_before_any_network(raw):
    resolver = fixed(PUBLIC_IP)
    backend = ToLocal(1)
    with pytest.raises(ProbeError) as caught:
        await probe_catalog(raw, resolver=resolver, inner_backend=backend)
    assert caught.value.message == MSG_URL
    assert resolver.calls == [] and backend.asked == []


@pytest.mark.parametrize(
    "answer",
    [
        ["127.0.0.1"],
        ["10.1.2.3"],
        ["169.254.169.254"],
        ["100.64.0.9"],
        ["::1"],
        ["::ffff:192.168.0.1"],
        ["224.0.0.251"],
        [PUBLIC_IP, "10.0.0.5"],  # хотя бы один внутренний адрес — отказ
        ["10.0.0.5", PUBLIC_IP],
        [],
    ],
)
async def test_name_resolving_to_forbidden_address_is_refused(answer):
    backend = ToLocal(1)
    with pytest.raises(ProbeError) as caught:
        await probe_catalog(
            "https://sneaky.example.test/mcp",
            resolver=fixed(*answer),
            inner_backend=backend,
        )
    assert caught.value.message == MSG_FORBIDDEN
    assert backend.asked == []  # ни одного подключения


@pytest.mark.parametrize(
    "raw",
    [
        "http://127.0.0.1:9/mcp",
        "http://localhost/mcp",
        "http://localhost./mcp",
        "http://[::1]/mcp",
        "http://[::ffff:127.0.0.1]/mcp",
        "http://169.254.169.254/latest/meta-data",
        "http://2130706433/mcp",
        "http://0x7f.1/mcp",
        "http://0/mcp",
    ],
)
async def test_literal_and_local_hosts_are_refused_by_system_resolver(raw):
    backend = ToLocal(1)
    with pytest.raises(ProbeError) as caught:
        await probe_catalog(raw, inner_backend=backend)
    # где имя не разрешилось вовсе, посетитель увидит нейтральный отказ
    assert caught.value.message in {MSG_FORBIDDEN, MSG_CONNECT}
    assert backend.asked == []


async def test_dns_answer_is_used_once_and_connection_is_pinned(shipping_app):
    async with serve_app(shipping_app) as base:
        backend = ToLocal(port_of(base))
        calls = []

        async def rebinding(host, port):
            # второй вопрос получил бы внутренний адрес; шлюз его не задаёт
            calls.append(host)
            return [PUBLIC_IP] if len(calls) == 1 else ["127.0.0.1"]

        target, tools = await probe_catalog(
            f"http://localhost:{port_of(base)}/mcp",
            resolver=rebinding,
            inner_backend=backend,
        )
    assert calls == ["localhost"]
    assert backend.asked and set(backend.asked) == {
        PUBLIC_IP
    }  # TCP идёт на проверенный IP, не на имя
    assert [t.name for t in tools] == ["shipping_quote"]
    assert target.ips == [PUBLIC_IP]


async def test_pinned_backend_refuses_other_host_or_port():
    state = _State()
    backend = PinnedBackend(
        Target("http://a.test/mcp", "a.test", 80, [PUBLIC_IP]), state, ToLocal(1)
    )
    for host, port in [("b.test", 80), ("a.test", 8080), ("127.0.0.1", 80)]:
        with pytest.raises(ProbeError):
            await backend.connect_tcp(host, port)
    assert not state.connected


async def test_redirect_is_not_followed():
    reached = []

    async def handler(scope, receive, send):
        reached.append(scope["path"])
        await RedirectResponse("/catalog", status_code=307)(scope, receive, send)

    async with serve_app(raw_app(handler)) as base:
        with pytest.raises(ProbeError) as caught:
            await probe_catalog(
                "http://seller.example.test/mcp",
                resolver=fixed(PUBLIC_IP),
                inner_backend=ToLocal(port_of(base)),
            )
    assert caught.value.message == MSG_NOT_MCP
    assert reached and set(reached) == {"/mcp"}


async def test_oversized_reply_is_cut_with_tidy_error():
    async def handler(scope, receive, send):
        await Response(b"x" * (MAX_BYTES * 3), media_type="application/json")(
            scope, receive, send
        )

    async with serve_app(raw_app(handler)) as base:
        with pytest.raises(ProbeError) as caught:
            await probe_catalog(
                "http://seller.example.test/mcp",
                resolver=fixed(PUBLIC_IP),
                inner_backend=ToLocal(port_of(base)),
            )
    assert caught.value.message == MSG_TOO_LARGE


async def test_non_mcp_reply_and_refused_connection_have_neutral_errors():
    async def handler(scope, receive, send):
        await PlainTextResponse("привет, я сайт")(scope, receive, send)

    async with serve_app(raw_app(handler)) as base:
        with pytest.raises(ProbeError) as caught:
            await probe_catalog(
                "http://seller.example.test/mcp",
                resolver=fixed(PUBLIC_IP),
                inner_backend=ToLocal(port_of(base)),
            )
    assert caught.value.message == MSG_NOT_MCP
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        dead = closed.getsockname()[1]
    with pytest.raises(ProbeError) as caught:
        await probe_catalog(
            "http://seller.example.test/mcp",
            resolver=fixed(PUBLIC_IP),
            inner_backend=ToLocal(dead),
        )
    assert caught.value.message == MSG_CONNECT


async def test_slow_server_is_cut_by_total_timeout(monkeypatch):
    monkeypatch.setattr(probe_module, "TOTAL_TIMEOUT_S", 0.6)

    async def handler(scope, receive, send):
        await asyncio.sleep(5)

    async with serve_app(raw_app(handler)) as base:
        started = asyncio.get_running_loop().time()
        with pytest.raises(ProbeError) as caught:
            await probe_catalog(
                "http://seller.example.test/mcp",
                resolver=fixed(PUBLIC_IP),
                inner_backend=ToLocal(port_of(base)),
            )
        assert asyncio.get_running_loop().time() - started < 3
    assert caught.value.message == MSG_NOT_MCP
    assert probe_module.TOTAL_TIMEOUT_S <= 8


def test_total_timeout_is_within_the_limit():
    assert probe_module.TOTAL_TIMEOUT_S <= 8 and probe_module.MAX_URL <= 300


@pytest.mark.parametrize("env", ["HTTP_PROXY", "ALL_PROXY", "HTTPS_PROXY"])
async def test_proxy_environment_cannot_bypass_the_pin(monkeypatch, shipping_app, env):
    monkeypatch.setenv(env, "http://127.0.0.1:9")
    async with serve_app(shipping_app) as base:
        _, tools = await probe_catalog(
            f"http://localhost:{port_of(base)}/mcp",
            resolver=fixed(PUBLIC_IP),
            inner_backend=ToLocal(port_of(base)),
        )
    assert [t.name for t in tools] == ["shipping_quote"]


# --- маршрут /demo/probe --------------------------------------------------


@asynccontextmanager
async def stand(**kwargs):
    host = DemoStand(**kwargs)
    async with (
        host.lifespan(),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=host), base_url="http://localhost:8000"
        ) as client,
    ):
        yield host, client


async def ask(client, url, **kwargs):
    return await client.post("/demo/probe", json={"url": url}, **kwargs)


async def test_form_proposes_prices_for_the_builtin_example():
    async with stand(probe_limit=50) as (host, client):
        example = (await client.get("/demo/data.json")).json()["example"]
        assert example == f"http://127.0.0.1:{host._shipping[2]}/mcp"
        before = sorted(p.name for p in host._tmp.iterdir())
        response = await ask(client, example)
        assert response.status_code == 200, response.text
        body = response.json()
        assert [row["name"] for row in body["tools"]] == ["shipping_quote"]
        expected = default_prices(["shipping_quote"]).tools["shipping_quote"]
        assert body["tools"][0]["price"] == expected
        assert body["cashier"] == "правило" and body["tools"][0]["source"]
        assert f"--upstream {example}" in body["commands"]
        assert "rubl402 serve" in body["commands"]
        assert (
            sorted(p.name for p in host._tmp.iterdir()) == before
        )  # ничего не записано
        # внутреннее имя из фиксированного списка тоже работает
        named = await ask(client, "http://shipping.demo.internal/mcp")
        assert named.status_code == 200
        assert [r["name"] for r in named.json()["tools"]] == ["shipping_quote"]


async def test_public_stand_accepts_only_fixed_internal_names():
    async with stand(public_host="demo.example.test", probe_limit=50) as (host, client):
        headers = {"Host": "demo.example.test", "Origin": "https://demo.example.test"}
        shown = (
            await client.get("/demo/data.json", headers={"Host": "demo.example.test"})
        ).json()
        assert shown["example"] == "http://shipping.demo.internal/mcp"
        ok = await ask(client, shown["example"], headers=headers)
        assert (
            ok.status_code == 200 and ok.json()["tools"][0]["name"] == "shipping_quote"
        )
        for port in (host._seller[2], host._shipping[2], 1):
            denied = await ask(client, f"http://127.0.0.1:{port}/mcp", headers=headers)
            assert denied.status_code == 422
            assert denied.json()["error"] in SAFE_MESSAGES
        other = await ask(
            client, "http://shipping.demo.internal:81/mcp", headers=headers
        )
        assert other.status_code == 422


async def test_local_stand_opens_only_the_builtin_sellers():
    async with stand(probe_limit=50) as (host, client):
        ports = {host._seller[2], host._shipping[2]}
        free = max(ports) + 1
        for url in (
            f"http://127.0.0.1:{free}/mcp",
            f"http://localhost:{free}/mcp",
            "http://127.0.0.1:1/mcp",
            f"http://127.0.0.1:{host._shipping[2]}/other",
            f"http://127.0.0.1:{host._shipping[2]}/mcp?x=1",
            "http://10.0.0.1/mcp",
            "http://169.254.169.254/latest/meta-data",
        ):
            denied = await ask(client, url)
            assert denied.status_code == 422, url
            assert denied.json()["error"] in SAFE_MESSAGES
        ok = await ask(client, f"http://localhost:{host._seller[2]}/mcp")
        assert ok.status_code == 200


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.1/mcp",
        "http://192.168.0.1/mcp",
        "http://[::1]/mcp",
        "http://169.254.169.254/latest/meta-data/",
        "http://user:pass@example.test/mcp",
        "ftp://example.test/mcp",
        "https://example.test/" + "a" * 400,
    ],
)
async def test_route_hides_internal_details_in_errors(url):
    async with stand(probe_limit=50) as (_, client):
        response = await ask(client, url)
    assert response.status_code in (413, 422)
    text = response.text
    for leak in ("169.254", "10.0.0.1", "192.168", "Traceback", "httpx", "::1"):
        assert leak not in text
    if response.status_code == 422:
        assert response.json()["error"] in SAFE_MESSAGES


async def test_route_accepts_only_url_in_json_from_own_origin():
    async with stand(probe_limit=50) as (_, client):
        bad = [
            client.post("/demo/probe", content=b'{"url":"http://a.test/mcp"}'),
            client.post(
                "/demo/probe",
                json={"url": "a"},
                headers={"Origin": "https://evil.test"},
            ),
            client.post("/demo/probe", json={"url": "a", "token": "tok-123"}),
            client.post("/demo/probe", json={}),
        ]
        assert [(await r).status_code for r in bad] == [415, 403, 400, 400]
        assert (await ask(client, ["x"])).status_code == 422


async def test_probe_rate_limit_is_stricter_than_scenarios():
    async with stand() as (_, client):
        codes = [(await ask(client, "ftp://x.test")).status_code for _ in range(6)]
        assert codes.count(429) >= 2 and codes[:4] == [422] * 4
    async with stand(probe_limit=1) as (_, client):
        assert (await ask(client, "ftp://x.test")).status_code == 422
        limited = await ask(client, "ftp://x.test")
        assert limited.status_code == 429 and limited.headers["retry-after"] == "60"


async def test_one_probe_at_a_time(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(url, **kwargs):
        started.set()
        await release.wait()
        raise ProbeError(MSG_CONNECT)

    monkeypatch.setattr(demo_stand, "probe_catalog", slow)
    async with stand(probe_limit=50) as (_, client):
        first = asyncio.create_task(ask(client, "https://a.example.test/mcp"))
        await started.wait()
        second = await ask(client, "https://b.example.test/mcp")
        assert second.status_code == 409
        release.set()
        assert (await first).status_code == 422
        started.clear()
        release.set()
        assert (await ask(client, "https://c.example.test/mcp")).status_code == 422


async def test_foreign_text_is_cleaned_and_reaches_model_like_onboard(monkeypatch):
    hidden = chr(0x202E) + chr(0x200B)
    tool = demo_stand.ToolDef(
        "ok_tool",
        "Смотри https://evil.example.test/x и www.evil.example.test "
        + hidden
        + "ключ r402_secretvalue "
        + "я" * 400,
        {},
    )
    weird = demo_stand.ToolDef("<b>x</b>", "bad", {})
    service = demo_stand.ToolDef("r402_balance", "служебный", {})

    async def fake_probe(url, **kwargs):
        return None, [tool, weird, service]

    llm = FakeLLM(
        [
            ("call", "set_price", {"tool": "ok_tool", "kopecks": 900}),
            ("say", "готово"),
        ]
    )

    class Config:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self, *args, **kwargs):
            return await llm.run(*args, **kwargs)

        async def aclose(self):
            pass

    monkeypatch.setattr(demo_stand, "probe_catalog", fake_probe)
    monkeypatch.setattr(demo_stand, "OpenAICompatLLM", Config)
    config = LlmConfig("http://127.0.0.1:1/v1", "key-x", "модель-х")
    async with stand(llm=config, llm_cap=3, probe_limit=50) as (_, client):
        response = await ask(client, "https://a.example.test/mcp")
        body = response.json()
    rows = {row["name"]: row for row in body["tools"]}
    assert "r402_balance" not in rows and body["skipped"] == 1
    description = rows["ok_tool"]["description"]
    assert (
        "evil.example.test" not in description and "r402_secretvalue" not in description
    )
    assert hidden[0] not in description and len(description) <= 160
    assert rows["ok_tool"]["price"] == 900 and rows["ok_tool"]["source"] == "модель"
    assert body["cashier"] == "модель"
    # модели ушёл тот же каталог, что и в onboard: данные, без ссылок и скрытых знаков
    assert "evil.example.test" not in llm.transcript and hidden[0] not in llm.transcript
    assert llm.tool_names == [["set_price"]]


async def test_cap_exhausted_or_off_uses_rule(monkeypatch):
    async def fake_probe(url, **kwargs):
        return None, [demo_stand.ToolDef("a", "b", {})]

    monkeypatch.setattr(demo_stand, "probe_catalog", fake_probe)
    async with stand(probe_limit=50) as (_, client):
        body = (await ask(client, "https://a.example.test/mcp")).json()
    assert body["cashier"] == "правило"
    assert body["tools"][0]["price"] == default_prices(["a"]).tools["a"]


async def test_tool_count_is_limited(monkeypatch):
    async def fake_probe(url, **kwargs):
        return None, [demo_stand.ToolDef(f"t{i}", "d", {}) for i in range(100)]

    monkeypatch.setattr(demo_stand, "probe_catalog", fake_probe)
    async with stand(probe_limit=50) as (_, client):
        body = (await ask(client, "https://a.example.test/mcp")).json()
    assert len(body["tools"]) == demo_stand.PROBE_MAX_TOOLS and body["truncated"]


async def test_page_has_the_form_and_no_token_field():
    async with stand() as (_, client):
        page = (await client.get("/demo")).text
        script = (await client.get("/static/demo.js")).text
    for text in ("Подключить свой MCP-сервер", "Предложить прайс", "Подставить пример"):
        assert text in page
    assert page.count("<input") == 1 and 'id="probe-url"' in page  # поля токена нет
    assert "textContent" in script and "innerHTML" not in script
