"""Защищённый транспорт к серверам продавцов и реестр шлюзов."""

import pytest
from helpers import serve_app
from saas_support import (
    NOW,
    PUBLIC_IP,
    SECRET,
    SELLER_PRICES,
    ToLocal,
    examples_for,
    fixed,
    seller_app,
    write_prices,
)
from starlette.responses import RedirectResponse

from rubl402.demo.probe import Examples, ProbeError
from rubl402.saas.crypto import TokenBox
from rubl402.saas.registry import GatewayRegistry, NotConfigured
from rubl402.saas.store import ControlDB
from rubl402.saas.transport import CheckedBackend, checked_transport
from rubl402.upstream import McpUpstream, UpstreamError

URL = "http://localhost:8080/mcp"


def upstream_for(url, transport, token=None):
    return McpUpstream(url, token, timeout=5, transport=transport)


async def test_every_connection_is_checked_again_not_only_the_first():
    # имя сначала указывало на публичный адрес, потом начало указывать во внутреннюю сеть
    state = {"ip": PUBLIC_IP}

    async def resolver(host, port):
        return [state["ip"]]

    async with serve_app(seller_app()) as base:
        backend = ToLocal(int(base.rsplit(":", 1)[1]))
        transport = checked_transport(URL, resolver=resolver, inner_backend=backend)
        up = upstream_for(URL, transport)
        assert [t.name for t in await up.list_tools()] == ["ping", "company_check"]
        opened = len(backend.asked)
        state["ip"] = "10.0.0.5"
        with pytest.raises(UpstreamError):
            await up.list_tools()
        await transport.close_for_real()
    assert set(backend.asked) == {PUBLIC_IP}  # во внутренний адрес не соединялись
    assert len(backend.asked) == opened


@pytest.mark.parametrize(
    "address",
    ["169.254.169.254", "127.0.0.1", "10.1.2.3", "::ffff:10.0.0.1", "::1"],
)
async def test_gateway_calls_to_internal_addresses_are_refused(address):
    backend = ToLocal(1)
    transport = checked_transport(
        URL, resolver=fixed(PUBLIC_IP, address), inner_backend=backend
    )
    with pytest.raises(UpstreamError):
        await upstream_for(URL, transport).call("company_check", {"inn": "1"})
    assert backend.asked == []
    await transport.close_for_real()


async def test_redirect_from_seller_is_not_followed_and_token_does_not_leave():
    seen = []

    async def handler(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        seen.append((scope["path"], dict(scope["headers"]).get(b"authorization")))
        await RedirectResponse("/elsewhere", status_code=307)(scope, receive, send)

    async with serve_app(handler) as base:
        transport = checked_transport(
            URL,
            resolver=fixed(PUBLIC_IP),
            inner_backend=ToLocal(int(base.rsplit(":", 1)[1])),
        )
        with pytest.raises(UpstreamError):
            await upstream_for(URL, transport, "up-token-1").list_tools()
        await transport.close_for_real()
    assert {path for path, _ in seen} == {"/mcp"}


async def test_backend_connects_only_to_the_saved_host_and_port():
    backend = CheckedBackend(URL, fixed(PUBLIC_IP), Examples(), ToLocal(1))
    for host, port in [("other.test", 8080), ("localhost", 80)]:
        with pytest.raises(ProbeError):
            await backend.connect_tcp(host, port)


async def test_loopback_is_open_only_through_explicit_examples():
    async with serve_app(seller_app()) as base:
        loop_url = base + "/mcp"
        closed = checked_transport(loop_url)
        with pytest.raises(UpstreamError):
            await upstream_for(loop_url, closed).list_tools()
        await closed.close_for_real()
        opened = checked_transport(loop_url, examples=examples_for(base))
        assert await upstream_for(loop_url, opened).list_tools()
        await opened.close_for_real()
        other = checked_transport(
            loop_url, examples=Examples(loopback_ports=frozenset({1}))
        )
        with pytest.raises(UpstreamError):
            await upstream_for(loop_url, other).list_tools()
        await other.close_for_real()


# --- реестр --------------------------------------------------------------


@pytest.fixture
def db(tmp_path):
    control = ControlDB(tmp_path / "control.db", TokenBox(SECRET))
    yield control
    control.close()


def make_registry(db, tmp_path, base, **kwargs):
    return GatewayRegistry(
        db,
        tmp_path,
        public_host="",
        bind_host="127.0.0.1",
        bind_port=8000,
        examples=examples_for(base),
        **kwargs,
    )


def add_seller(db, registry, base, n, mode="test"):
    seller = db.create_seller(f"s{n}@example.com", "h", NOW)
    db.save_server(seller, base + "/mcp", "", f"Лавка {n}", NOW)
    write_prices(registry.paths(seller)[1], SELLER_PRICES)
    if mode != "test":
        db.save_payment(seller, mode, "yk-tok-1", NOW)
    return seller


async def test_unconfigured_seller_cannot_build(db, tmp_path):
    async with serve_app(seller_app()) as base:
        registry = make_registry(db, tmp_path, base)
        seller = db.create_seller("a@example.com", "h", NOW)
        with pytest.raises(NotConfigured):
            async with registry.acquire(seller):
                pass
        db.save_server(seller, base + "/mcp", "", "", NOW)
        with pytest.raises(NotConfigured):  # прайса нет
            async with registry.acquire(seller):
                pass
        add = add_seller(db, registry, base, 2, mode="yookassa")
        db.save_payment(add, "test", None, NOW)
        assert registry.active() == 0


async def test_gateway_is_built_lazily_with_own_ledger_and_rebuilt_after_invalidate(
    db, tmp_path
):
    async with serve_app(seller_app()) as base:
        registry = make_registry(db, tmp_path, base)
        one, two = add_seller(db, registry, base, 1), add_seller(db, registry, base, 2)
        assert registry.active() == 0
        async with registry.acquire(one) as first:
            ledger_one = first.ledger
        async with registry.acquire(two) as other:
            assert other.ledger is not ledger_one
        assert registry.paths(one)[0].is_file() and registry.paths(two)[0].is_file()
        assert registry.paths(one)[0] != registry.paths(two)[0]
        async with registry.acquire(one) as again:
            assert again is first
        await registry.invalidate(one)
        assert first.task.done()  # lifespan завершён, журнал закрыт
        async with registry.acquire(one) as rebuilt:
            assert rebuilt is not first
        await registry.close()
        assert registry.active() == 0


async def test_no_more_than_max_active_and_oldest_unused_is_closed(db, tmp_path):
    async with serve_app(seller_app()) as base:
        registry = make_registry(db, tmp_path, base, max_active=2)
        sellers = [add_seller(db, registry, base, n) for n in range(3)]
        entries = []
        for seller in sellers:
            async with registry.acquire(seller) as entry:
                entries.append(entry)
        assert registry.active() == 2
        assert entries[0].task.done()  # давно не использованный закрыт корректно
        assert not entries[2].task.done()
        async with registry.acquire(sellers[0]) as rebuilt:  # вернулся — собран заново
            assert rebuilt is not entries[0]
        await registry.close()


async def test_busy_gateway_is_not_evicted(db, tmp_path):
    async with serve_app(seller_app()) as base:
        registry = make_registry(db, tmp_path, base, max_active=1)
        one, two = add_seller(db, registry, base, 1), add_seller(db, registry, base, 2)
        async with registry.acquire(one) as busy:
            async with registry.acquire(two):
                pass
            assert not busy.task.done()  # идёт вызов: превышение временное
            assert registry.active() == 2
        async with registry.acquire(two):
            pass
        assert registry.active() == 1
        await registry.close()


# --- квитанции и заверение в режиме сервиса ---------------------------------


@pytest.fixture(autouse=True)
def _no_anchor_env(monkeypatch):
    monkeypatch.delenv("RECEIPT_ANCHOR_INTERVAL_SECONDS", raising=False)


@pytest.mark.parametrize(
    "urls", ["http://a.test", "https://10.0.0.5", "https://localhost", "мусор"]
)
def test_bad_calendar_address_stops_the_service_not_the_sellers(db, tmp_path, urls):
    """Адрес разбирается при создании реестра, а не при сборке шлюза продавца."""
    with pytest.raises(ValueError, match="RECEIPT_ANCHOR_URLS"):
        make_registry(
            db, tmp_path, "http://127.0.0.1:1", receipt_secret=SECRET, anchor_urls=urls
        )


@pytest.mark.parametrize("interval", [0, -1, 0.001, 59, 1e308, float("nan")])
def test_bad_anchor_interval_stops_the_service(db, tmp_path, interval):
    with pytest.raises(ValueError, match="RECEIPT_ANCHOR_INTERVAL_SECONDS"):
        make_registry(db, tmp_path, "http://127.0.0.1:1", anchor_interval=interval)


@pytest.mark.parametrize("source", ["argument", "default"])
async def test_anchor_settings_reach_the_seller_gateway(
    db, tmp_path, monkeypatch, source
):
    extra, expected = {}, 86400.0
    if source == "argument":
        extra, expected = {"anchor_interval": 7200.0}, 7200.0
    async with serve_app(seller_app()) as base:
        registry = make_registry(
            db,
            tmp_path,
            base,
            receipt_secret=SECRET,
            anchor_urls="https://a.test",
            **extra,
        )
        seller = add_seller(db, registry, base, 1)
        async with registry.acquire(seller) as entry:
            assert entry.settings.receipt_anchor_urls == "https://a.test"
            assert entry.settings.receipt_anchor_interval_seconds == expected
        await registry.close()


async def _paid_receipt(entry):
    from helpers import register_payment

    from rubl402.receipts import META_KEY

    ledger = entry.ledger
    account = ledger.create_account("h")
    register_payment(ledger, account, "pay-1", 10000, "https://pay.test/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    out = await entry.app.state.gateway.call(
        account, "company_check", {"inn": "7707083893"}
    )
    assert not out.is_error
    return out.meta[META_KEY]


@pytest.mark.parametrize("mode,live", [("test", False), ("yookassa", True)])
async def test_receipt_of_a_test_seller_is_not_live(db, tmp_path, mode, live):
    """Тестовый режим продавца — деньги ненастоящие, и квитанция говорит об этом
    под подписью; у боевого продавца она боевая."""
    from rubl402 import receipts
    from rubl402.receipts import ReceiptSigner

    async with serve_app(seller_app()) as base:
        registry = make_registry(db, tmp_path, base, receipt_secret=SECRET)
        seller = add_seller(db, registry, base, 1, mode=mode)
        async with registry.acquire(seller) as entry:
            receipt = await _paid_receipt(entry)
        await registry.close()
    assert receipt["body"]["livemode"] is live
    assert receipt["body"]["amount_kopecks"] == SELLER_PRICES["company_check"]
    assert receipts.verify(receipt, ReceiptSigner(SECRET).public_keys()) is True
