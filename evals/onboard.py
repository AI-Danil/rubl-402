"""З6. Подключение второго продавца от init до первого платного ответа."""

import asyncio
import logging
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from evals.live_run import RESULTS, buyer, serve
from examples.shipping_seller.server import build_seller_app
from rubl402.app import build_app
from rubl402.auth import hash_key, new_key
from rubl402.config import Settings
from rubl402.ledger import Ledger
from rubl402.prices import load_prices
from rubl402.upstream import McpUpstream
from tests.fakes import FakeYooKassa

TOOL = "shipping_quote"
INPUT = {"weight_kg": 3}


async def trial(seller, direct, *, live, folder):
    env = os.environ.copy()
    # Модель участвует только в назначении цены. Платёжный токен в init не нужен.
    for key in list(env):
        if key.startswith(("YOOKASSA_", "TELEGRAM_")) or (
            not live and key.startswith("LLM_")
        ):
            env.pop(key)
    db = folder / "gateway.db"
    price_file = folder / "prices.json"
    key = new_key()
    prepaid = 100000
    fixture = Ledger(str(db))
    try:
        account = fixture.create_account(hash_key(key))
        row = fixture.reserve_payment(account, prepaid)
        assert fixture.attach_payment(row, "fixture", "") and fixture.credit_payment(
            "fixture", prepaid
        )
    finally:
        fixture.close()
    start = time.perf_counter()
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("rubl402")),
        "init",
        "--upstream",
        seller + "/mcp",
        "--yes",
        "--output",
        str(price_file),
        cwd=folder,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"init завершился с кодом {process.returncode}")
    after_init = time.perf_counter()
    price = load_prices(str(price_file)).tools[TOOL]
    assert price > 0
    settings = Settings(
        upstream_url=seller + "/mcp", db_path=str(db), prices_path=str(price_file)
    )
    app = build_app(settings, yookassa=FakeYooKassa())
    async with serve(app) as gateway, buyer(gateway, key) as session:
        tools = await session.list_tools()
        assert TOOL in {t.name for t in tools.tools}
        result = await session.call_tool(TOOL, INPUT)
        elapsed = time.perf_counter() - start
        assert not result.is_error and result.structured_content == direct.structured
        assert (
            result.content[0].text == direct.text
            and app.state.ledger.balance(account) == prepaid - price
        )
    output = stdout.decode().lower()
    source = (
        "модель"
        if live
        and any(TOOL in line and "модел" in line for line in output.splitlines())
        else "по умолчанию"
    )
    return source, price, (after_init - start), elapsed


async def main():
    assert os.environ.get("LLM_MODEL") and os.environ.get("LLM_API_KEY")
    rows = []
    async with serve(build_seller_app()) as seller:
        direct = await McpUpstream(seller + "/mcp", None, timeout=10).call(TOOL, INPUT)
        assert not direct.is_error and direct.structured == {
            "weight_kg": 3,
            "amount_rub": 370,
        }
        for live in (False, True):
            with tempfile.TemporaryDirectory() as folder:
                rows.append(await trial(seller, direct, live=live, folder=Path(folder)))
    lines = [
        "# З6. Второй продавец одной командой",
        "",
        f"{datetime.now(UTC).isoformat(timespec='seconds')}. Команда замера: `. ~/.rubl402.env && uv run python -m evals.onboard`.",
        "Второй сервер examples/shipping_seller уже слушает локальный TCP. Пустая папка прайса, заранее подготовленный локальный баланс 1000 ₽. Запуск init читает список MCP-инструментов продавца и записывает прайс.",
        "Команда продавца: `rubl402 init --upstream URL/mcp --yes --output prices.json`. Затем драйвер запускает экземпляр шлюза, входит MCP-клиентом, читает список и вызывает shipping_quote для груза 3 кг. В обоих режимах получена котировка доставки 370 ₽ и проверено точное списание цены вызова.",
        "Один проход в каждом режиме. В отдельной колонке — продолжительность от старта CLI до записи прайса и завершения процесса. Полное время — от того же старта до ответа пользователю. Подготовка продавца, установка зависимостей и оплата человеком за пределами измерения. Живой магазин не используется.",
        "",
        "| Режим init | Источник цены | Цена вызова, ₽ | Только init, с | До платного результата, с |",
        "|---|---|---:|---:|---:|",
        *(
            f"| {mode} | {source} | {price / 100:.2f} | {init:.3f} | {total:.3f} |"
            for mode, (source, price, init, total) in zip(
                ("без модели", os.environ["LLM_MODEL"]), rows, strict=True
            )
        ),
    ]
    (RESULTS / "onboarding.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[-2:]))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
