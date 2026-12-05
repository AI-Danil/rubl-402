"""Сквозной прогон: пример продавца и шлюз на настоящих портах, клиент MCP с ключом."""

import importlib.util
import sys
from pathlib import Path

import httpx2
import pytest
from fakes import FakeYooKassa
from helpers import Clock, make_settings, serve_app
from mcp import ClientSession, MCPError
from mcp.client.streamable_http import streamable_http_client

from rubl402 import cli
from rubl402.app import build_app
from rubl402.auth import hash_key
from rubl402.ledger import Ledger

SELLER_PATH = Path(__file__).parent.parent / "examples" / "demo_seller" / "server.py"
SELLER_PRICES = SELLER_PATH.parent / "prices.json"


def load_seller():
    spec = importlib.util.spec_from_file_location("demo_seller_server", SELLER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["demo_seller_server"] = module
    spec.loader.exec_module(module)
    return module


async def mcp_over_http(base, key):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def session():
        async with (
            httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}) as http,
            streamable_http_client(f"{base}/mcp", http_client=http) as (
                read,
                write,
            ),
            ClientSession(read, write) as s,
        ):
            await s.initialize()
            yield s

    return session()


async def get_key(base):
    async with httpx2.AsyncClient() as http:
        response = await http.post(f"{base}/keys")
    import re

    return re.search(r"r402_[A-Za-z0-9_-]{20,}", response.text).group(0)


async def test_from_payment_required_to_first_paid_call(tmp_path):
    seller = load_seller().build_seller_app()
    clock, yk = Clock(), FakeYooKassa()
    async with serve_app(seller) as seller_base:
        settings = make_settings(
            tmp_path,
            upstream_url=f"{seller_base}/mcp",
            prices_path=str(SELLER_PRICES),
        )
        app = build_app(settings, yookassa=yk, monotonic=clock)
        async with serve_app(app) as base:
            key = await get_key(base)
            async with await mcp_over_http(base, key) as s:
                names = {t.name for t in (await s.list_tools()).tools}
                assert {"ping", "company_check", "r402_topup"} <= names
                assert (await s.call_tool("ping", {})).is_error is False  # бесплатный

                first = await s.call_tool("company_check", {"inn": "7707083893"})
                assert first.is_error
                assert first.structured_content["error"] == "payment_required"

                topup = await s.call_tool("r402_topup", {"request": "пополни"})
                assert not topup.is_error and topup.structured_content["payment_url"]
                (payment_id,) = yk.payments
                yk.pay(payment_id)
                clock.advance(11)

                paid = await s.call_tool("company_check", {"inn": "7707083893"})
                assert not paid.is_error and "вымышленные" in paid.content[0].text
                balance = app.state.ledger.balance(
                    app.state.ledger.account_by_key_hash(hash_key(key))
                )
                assert balance == 10000 - 1500  # пакет p100 минус цена справки

                # отозванный ключ перестаёт работать сразу
                account = app.state.ledger.account_by_key_hash(hash_key(key))
                app.state.ledger.revoke_account(account)
                with pytest.raises(MCPError):
                    await s.call_tool("company_check", {"inn": "7707083893"})
                async with httpx2.AsyncClient() as http:
                    raw = await http.post(
                        f"{base}/mcp",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={
                            "Authorization": f"Bearer {key}",
                            "Accept": "application/json, text/event-stream",
                        },
                    )
                assert raw.status_code == 401


async def test_second_serve_on_same_database_exits_and_cancels_nothing(
    tmp_path, monkeypatch
):
    settings = make_settings(tmp_path, prices_path=str(SELLER_PRICES))
    ledger = Ledger(settings.db_path)
    account = ledger.create_account("h")
    ledger.close()
    holder = cli._lock(settings.db_path)
    assert holder is not None
    for name, value in {
        "DB_PATH": settings.db_path,
        "PRICES_PATH": settings.prices_path,
        "UPSTREAM_URL": settings.upstream_url,
        "YOOKASSA_MCP_TOKEN": "tok-1",
    }.items():
        monkeypatch.setenv(name, value)
    assert cli.main(["serve", "--port", "0"]) == 2
    holder.close()
    ledger = Ledger(settings.db_path)
    try:
        assert ledger.balance(account) == 0 and not ledger.events()
    finally:
        ledger.close()


def test_serve_refuses_missing_prices_and_public_bind_without_host(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "gw.db"))
    monkeypatch.setenv("PRICES_PATH", str(tmp_path / "нет.json"))
    monkeypatch.setenv("UPSTREAM_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setenv("YOOKASSA_MCP_TOKEN", "tok-1")
    assert cli.main(["serve"]) == 2
    assert "rubl402 init" in capsys.readouterr().err
    monkeypatch.setenv("PRICES_PATH", str(SELLER_PRICES))
    assert cli.main(["serve", "--host", "0.0.0.0"]) == 2
    assert "PUBLIC_HOST" in capsys.readouterr().err


def test_revoke_command(tmp_path, monkeypatch, capsys):
    db = tmp_path / "gw.db"
    ledger = Ledger(str(db))
    account = ledger.create_account(hash_key("r402_x"))
    ledger.close()
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("UPSTREAM_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setenv("YOOKASSA_MCP_TOKEN", "tok-1")
    assert cli.main(["revoke", str(account)]) == 0
    assert cli.main(["revoke", "999"]) == 1
    ledger = Ledger(str(db))
    try:
        assert ledger.account_by_key_hash(hash_key("r402_x")) is None
    finally:
        ledger.close()
