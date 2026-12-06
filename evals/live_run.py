"""Одна тестовая покупка. Повторный запуск сверяет тот же счёт.

Из корня репозитория: . ~/.rubl402.env && uv run python -m evals.live_run
"""

import argparse
import asyncio
import fcntl
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import sys
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from examples.demo_seller.server import build_seller_app
from rubl402.app import build_app
from rubl402.auth import hash_key
from rubl402.config import load_settings
from rubl402.ledger import Ledger

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".work"
STATE = WORK / "live-probe"
RESULTS = ROOT / "evals" / "results"
DB = STATE / "gateway.db"
PAY_LINK = WORK / "PAY-LINK.txt"
TOOLS = (
    "create_invoice",
    "get_invoice",
    "get_payment",
    "get_payments",
    "create_payment",
    "get_refunds",
    "get_refund",
)


@asynccontextmanager
async def serve(app):
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=0, access_log=False, log_level="error"
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(45):
            while not server.started:
                if task.done():
                    task.result()
                    raise RuntimeError("Сервис завершился при старте")
                await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@asynccontextmanager
async def buyer(base, key):
    async with (
        httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {key}"}, timeout=90
        ) as http,
        streamable_http_client(base + "/mcp", http_client=http) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


def snapshot():
    with sqlite3.connect(DB) as db:
        invoices = db.execute(
            "SELECT count(*), min(status), min(amount) FROM payments"
        ).fetchone()
        entries = dict(
            db.execute("SELECT kind, sum(amount) FROM entries GROUP BY kind")
        )
        calls = Counter(
            {
                (tool, ok): n
                for tool, ok, n in db.execute(
                    "SELECT tool, ok, count(*) FROM mcp_calls GROUP BY tool, ok"
                )
            }
        )
    return invoices, entries, calls


def emit(stage):
    (n, status, amount), entries, calls = snapshot()
    time = datetime.now(UTC).isoformat(timespec="seconds")
    usage_file = STATE / "usage.json"
    usage = json.loads(usage_file.read_text()) if usage_file.exists() else {}
    lines = [
        "# Живая покупка через MCP",
        "",
        f"Обновлено {time}. Один сценарий, один покупатель, строк пополнения в SQLite: {n}.",
        "Команда из корня: `. ~/.rubl402.env && uv run python -m evals.live_run`.",
        "Два локальных сервиса на TCP: пример продавца и шлюз. Настоящие MCP тестового магазина ЮKassa и API модели.",
        "База прогона сохраняется локально. Повторный запуск проверяет тот же счёт.",
        "Прайс взят у demo_seller. Для тестовой оплаты доступен только его минимальный пакет.",
        "",
        f"Результат: {stage}.",
        f"Статус строки в журнале: {status or 'нет'}.",
        f"Запрошено {(amount or 0) / 100:.2f} ₽, зачислено {entries.get('topup', 0) / 100:.2f} ₽, списано с учётом отмен {(-entries.get('charge', 0) - entries.get('reversal', 0)) / 100:.2f} ₽.",
    ]
    if usage:
        lines.append(
            f"Ответов API модели: {usage['requests']}. Вход/выход: {usage['prompt_tokens']}/{usage['completion_tokens']} токенов. "
            f"Вызванные моделью инструменты по журналу: {', '.join(usage['tools']) or 'нет'}. "
            f"Выбор пакета моделью: {'подтверждён' if usage['selected'] else 'не подтверждён'}."
        )
    (RESULTS / "live-run.md").write_text("\n".join(lines) + "\n")
    audit_file = STATE / "audit.json"
    audit = json.loads(audit_file.read_text()) if audit_file.exists() else {}
    tick = audit.get("calls", {})
    lines = [
        "# З7. Инструменты ЮKassa в журнале живой покупки",
        "",
        f"Обновлено {time}. Команда: `uv run python -m evals.live_run` после загрузки окружения.",
        "Среда: настоящий MCP тестового магазина. Покупка и повторные проверки покупателем отдельно от такта Ревизора.",
        f"Отдельных тактов Ревизора: {int(bool(audit))}.",
        *(
            [
                "Команда: `uv run python -m evals.live_run --audit`. Канал: LogNotifier, только локально.",
                f"Исход такта: {audit['outcome']}. Записей о недоступном списке возвратов: {audit['forbidden']}.",
            ]
            if audit
            else []
        ),
        "",
        "| Инструмент | Покупка: успех | Покупка: ошибка | Ревизор: успех | Ревизор: ошибка |",
        "|---|---:|---:|---:|---:|",
        *(
            f"| {tool} | {calls[tool, 1] - tick.get(tool, [0, 0])[0]} | {calls[tool, 0] - tick.get(tool, [0, 0])[1]} | {tick.get(tool, [0, 0])[0]} | {tick.get(tool, [0, 0])[1]} |"
            for tool in TOOLS
        ),
    ]
    (RESULTS / "mcp-calls.md").write_text("\n".join(lines) + "\n")


async def audit_once(app):
    path = STATE / "audit.json"
    if path.exists():
        return
    async with serve(app):
        auditor = app.state.auditor
        if type(auditor.notifier).__name__ != "LogNotifier":
            raise RuntimeError("Проба требует локальный LogNotifier")
        before = snapshot()[2]
        outcome = await auditor.run_once()
        delta = snapshot()[2] - before
        assert not delta["create_invoice", 1] and not delta["create_payment", 1]
        calls = {tool: [delta[tool, 1], delta[tool, 0]] for tool in TOOLS}
        with sqlite3.connect(DB) as db:
            forbidden = db.execute(
                "SELECT count(*) FROM notes WHERE kind='refunds_forbidden'"
            ).fetchone()[0]
        path.write_text(
            json.dumps({"outcome": outcome, "calls": calls, "forbidden": forbidden})
        )


async def run(*, status_only=False, audit=False):
    if status_only and not DB.is_file():
        raise RuntimeError("База предыдущего запуска отсутствует")
    settings = load_settings()
    if not all(
        (
            settings.yookassa_mcp_token,
            settings.llm_base_url,
            settings.llm_api_key,
            settings.llm_model,
        )
    ):
        raise ValueError("Требуется окружение тестового магазина и модели")
    if settings.yookassa_mcp_url.rstrip("/") != "https://mcp.yookassa.ru":
        raise ValueError("Проверьте адрес MCP")
    prices = json.loads((ROOT / "examples/demo_seller/prices.json").read_text())
    prices["packages"] = [min(prices["packages"], key=lambda p: p["amount"])]
    price_path = STATE / "prices.json"
    price_path.write_text(json.dumps(prices, ensure_ascii=False))
    # Воспроизводимый локальный покупатель. Секрет и bearer не сохраняются.
    key = (
        "r402_"
        + hmac.new(
            settings.llm_api_key.encode(),
            b"rubl402/local-live-eval/buyer/v1",
            hashlib.sha256,
        ).hexdigest()
    )
    ledger = Ledger(str(DB))
    try:
        if ledger.account_by_key_hash(hash_key(key)) is None:
            if ledger.accounts():
                raise ValueError(
                    "Ключ окружения сменился, используйте исходное окружение"
                )
            ledger.create_account(hash_key(key))
    finally:
        ledger.close()
    (count, status, _), entries, previous_calls = snapshot()
    if status_only and not count:
        raise RuntimeError("Счёт для проверки отсутствует")
    net_charge = -entries.get("charge", 0) - entries.get("reversal", 0)
    if net_charge and not audit:
        if (STATE / "delivered").exists():
            emit("клиент уже получил проверенную справку, списание проведено один раз")
        else:
            emit(
                "в журнале есть списание, подтверждение получения справки отсутствует; повтор остановлен"
            )
        return
    if count and not audit and status not in {"pending", "succeeded"}:
        emit("требуется ручная сверка состояния, повторное создание заблокировано")
        return
    async with serve(build_seller_app()) as seller:
        app = build_app(
            replace(
                settings,
                upstream_url=seller + "/mcp",
                db_path=str(DB),
                prices_path=str(price_path),
                invoices_enabled=True,
                topup_mode="invoice",
                telegram_token="",
                telegram_chat_id="",
            )
        )
        if audit:
            await audit_once(app)
            stage = (
                "выдана платная справка"
                if (STATE / "delivered").exists()
                else "счёт создан, подтверждение платного результата ожидается"
            )
            emit(stage)
            return
        async with serve(app) as base, buyer(base, key) as session:
            report = await session.call_tool("company_check", {"inn": "7707083893"})
            if not report.is_error:
                assert report.structured_content["inn"] == "7707083893"
                entries = snapshot()[1]
                assert (
                    entries["charge"] + entries.get("reversal", 0)
                    == -prices["tools"]["company_check"]
                )
                (STATE / "delivered").write_text(datetime.now(UTC).isoformat())
                emit("оплата подтверждена, выдана справка продавца")
                return
            assert report.structured_content["error"] == "payment_required"
            if count:
                calls = snapshot()[2]
                if calls["get_invoice", 1] > previous_calls["get_invoice", 1]:
                    stage = "ЮKassa ответила на get_invoice, шлюз по-прежнему сообщает «нужна оплата»"
                else:
                    stage = "шлюз сообщает «нужна оплата», свежий успешный get_invoice не зафиксирован"
            else:
                marker = STATE / "create-attempted"
                # O_EXCL исключает новый удалённый вызов при обрыве после отправки.
                with marker.open("x") as file:
                    file.write(datetime.now(UTC).isoformat())
                topup = await session.call_tool(
                    "r402_topup",
                    {
                        "request": "Создай счёт на самый дешёвый пакет для одной справки."
                    },
                )
                model = app.state.cashier._llm
                usage = dict(getattr(model, "usage", {}))
                if usage:
                    names = [
                        event["text"]
                        for event in reversed(app.state.ledger.events(1000))
                        if event["kind"] == "cashier_tool"
                    ]
                    allowed = {
                        "list_packages",
                        "create_topup",
                        "create_invoice_topup",
                        "my_balance",
                        "check_my_payment",
                        "escalate",
                    }
                    usage["tools"] = [name for name in names if name in allowed]
                    usage["selected"] = not topup.is_error and bool(
                        {"create_topup", "create_invoice_topup"}.intersection(
                            usage["tools"]
                        )
                    )
                    (STATE / "usage.json").write_text(json.dumps(usage))
                if topup.is_error:
                    emit("платный вызов вернул 402, создание счёта завершилось ошибкой")
                    raise RuntimeError("Не получен счёт")
                assert (
                    topup.structured_content["amount_kopecks"]
                    == prices["packages"][0]["amount"]
                )
                stage = "платный вызов вернул 402, счёт создан и ожидает оплаты"
            account = app.state.ledger.account_by_key_hash(hash_key(key))
            payment = app.state.ledger.pending_payment(account)
            if payment and payment.kind == "invoice" and payment.url:
                fd = os.open(
                    PAY_LINK,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                    0o600,
                )
                with os.fdopen(fd, "w") as private_file:
                    os.fchmod(private_file.fileno(), 0o600)
                    private_file.write(payment.url + "\n")
            emit(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--status", action="store_true", help="проверить единственный существующий счёт"
    )
    parser.add_argument(
        "--audit", action="store_true", help="один такт Ревизора для существующей базы"
    )
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    RESULTS.mkdir(exist_ok=True, parents=True)
    logging.disable(logging.CRITICAL)
    with (STATE / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(run(status_only=args.status or args.audit, audit=args.audit))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        # Сообщения SDK могут включать адрес запроса и платёжную ссылку.
        print(f"Проба прервана ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(1)
