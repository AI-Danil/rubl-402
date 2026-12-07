"""Общее для тестов режима сервиса: локальный продавец и подмена сети."""

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from httpcore2 import AsyncNetworkBackend
from httpcore2._backends.auto import AutoBackend

from rubl402.demo.probe import Examples
from rubl402.prices import PriceList, default_prices, save_prices

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
PUBLIC_IP = "93.184.216.34"  # документационный пример публичного адреса
SECRET = "k" * 40
# цены теста: из них считаются ожидаемые суммы, а не из вывода кода
SELLER_PRICES = {"ping": 0, "company_check": 1500}


def seller_app(token: str | None = None):
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from examples.demo_seller.server import build_seller_app

    return build_seller_app(token)


def examples_for(base: str) -> Examples:
    """Тестовое исключение: только порт этого локального продавца."""
    return Examples(loopback_ports=frozenset({int(base.rsplit(":", 1)[1])}))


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


def write_prices(path: Path, tools: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    base = default_prices([])
    save_prices(str(path), PriceList(tools=dict(tools), packages=base.packages))
