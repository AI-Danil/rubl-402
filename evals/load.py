"""З4. 200 вызовов через Gateway к примеру продавца на локальном TCP."""

import asyncio
import logging
import platform
import statistics
import tempfile
import time
from datetime import UTC, datetime
from math import ceil
from pathlib import Path

from evals.live_run import RESULTS, ROOT, serve
from examples.demo_seller.server import build_seller_app
from rubl402.gateway import Gateway
from rubl402.ledger import Ledger
from rubl402.prices import load_prices
from rubl402.upstream import McpUpstream


async def wave(seller, path, concurrency):
    ledger = Ledger(str(path))
    prices = load_prices(str(ROOT / "examples/demo_seller/prices.json"))
    tool = "company_check"
    price = prices.tools[tool]
    accounts = []
    for i in range(200):
        acc = ledger.create_account(f"buyer-{i}")
        row = ledger.reserve_payment(acc, price)
        assert ledger.attach_payment(row, f"local-{i}", "")
        assert ledger.credit_payment(f"local-{i}", price)
        accounts.append(acc)
    gateway = Gateway(
        ledger, prices, McpUpstream(seller + "/mcp", None, timeout=60), None
    )
    slots = asyncio.Semaphore(concurrency)

    async def call(account):
        async with slots:
            start = time.perf_counter()
            result = await gateway.call(account, tool, {"inn": "7707083893"})
            elapsed = time.perf_counter() - start
            if result.is_error:
                assert "занят" in result.text
                assert ledger.balance(account) == price
                return None
            assert (
                result.structured["inn"] == "7707083893"
                and ledger.balance(account) == 0
            )
            return elapsed

    try:
        start = time.perf_counter()
        timings = await asyncio.gather(*(call(account) for account in accounts))
        elapsed = time.perf_counter() - start
        paid = sorted(t for t in timings if t is not None)
        assert paid
        p95 = paid[ceil(0.95 * len(paid)) - 1]
        return (
            concurrency,
            len(paid),
            len(accounts) - len(paid),
            elapsed,
            len(paid) / elapsed,
            statistics.median(paid) * 1000,
            p95 * 1000,
        )
    finally:
        await gateway.drain()
        ledger.close()


async def main():
    with tempfile.TemporaryDirectory() as td:
        async with serve(build_seller_app()) as seller:
            results = [
                await wave(seller, Path(td) / f"{limit}.db", limit)
                for limit in (200, 16)
            ]
    lines = [
        "# З4. Нагрузка на платный вызов",
        "",
        f"{datetime.now(UTC).isoformat(timespec='seconds')}. Команда: `uv run python -m evals.load`.",
        f"Один процесс Python {platform.python_version()}, {platform.system()} {platform.machine()}. Два прогона по 200 разных предоплаченных счетов.",
        "Вызов начинается в Gateway.call. Журнал SQLite на диске, продавец — настоящий demo_seller по MCP через loopback. Балансы подготовлены локально, ЮKassa и модель в замере не участвуют.",
        "Для каждого ответа проверены результат продавца и баланс. При отказе «занято» списание возвращено.",
        "Скорость рассчитана по успешным платным результатам за полное время волны. Перцентили — успешные вызовы, от входа в шлюз до ответа.",
        "",
        "| Одновременно | Выдано | Занято | Время, с | Выдано/с | p50, мс | p95, мс |",
        "|---:|---:|---:|---:|---:|---:|---:|",
        *(
            "| {} | {} | {} | {:.3f} | {:.2f} | {:.1f} | {:.1f} |".format(*row)
            for row in results
        ),
    ]
    (RESULTS / "load.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[-2:]))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
