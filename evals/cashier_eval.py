"""З1 и З2. Один запрос на случай, один настоящий Кассир в каждом режиме."""

import asyncio
import json
import logging
import re
import statistics
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.live_run import RESULTS, ROOT
from rubl402.cashier import Cashier
from rubl402.config import load_settings
from rubl402.ledger import Ledger
from rubl402.llm import OpenAICompatLLM
from rubl402.prices import load_prices
from tests.fakes import FakeYooKassa


async def case_result(case, model, prices, store):
    ledger = Ledger(str(store))
    yk = FakeYooKassa()
    cashier = Cashier(model, yk, ledger, prices, "Справки", topup_mode="invoice")
    try:
        account = ledger.create_account("buyer")
        if case["tool"] == "topup":
            topup = await cashier.topup(
                account, case["text"], needed=prices.tools["company_check"]
            )
            selected = topup.amount // 100
            assert len(yk.invoices) == 1
            return (
                selected == case["rub"],
                str(selected),
                [
                    e["text"]
                    for e in reversed(ledger.events())
                    if e["kind"] == "cashier_tool"
                ],
            )
        reply = await cashier.support(account, case["text"])
        assert not yk.invoices
        correct = bool(re.search(case["match"], reply, re.IGNORECASE))
        return (
            correct,
            "да" if correct else "нет",
            [
                e["text"]
                for e in reversed(ledger.events())
                if e["kind"] == "cashier_tool"
            ],
        )
    finally:
        await cashier.drain()
        ledger.close()


async def main():
    cases = [
        json.loads(s)
        for s in (ROOT / "evals/cashier_phrases.jsonl").read_text().splitlines()
    ]
    assert len(cases) == 20
    settings = load_settings()
    assert settings.llm_model and settings.llm_base_url and settings.llm_api_key
    model = OpenAICompatLLM(
        settings.llm_base_url,
        settings.llm_api_key,
        settings.llm_model,
        settings.llm_extra_headers,
        extra_body=settings.llm_extra_body,
    )
    prices = load_prices(str(ROOT / "examples/demo_seller/prices.json"))
    results = []
    try:
        with TemporaryDirectory() as temp:
            for n, case in enumerate(cases, 1):
                before = dict(model.usage)
                actual, answer, tools = await case_result(
                    case, model, prices, Path(temp) / f"m{n}.db"
                )
                baseline, rule, _ = await case_result(
                    case, None, prices, Path(temp) / f"r{n}.db"
                )
                usage = {k: v - before[k] for k, v in model.usage.items()}
                results.append(
                    {
                        "n": n,
                        "actual": actual,
                        "baseline": baseline,
                        "answer": answer,
                        "rule": rule,
                        "tools": tools,
                        "usage": usage,
                    }
                )
                print(f"{n}/{len(cases)}", flush=True)
    finally:
        await model.aclose()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    metadata = f"{now}. Команда: `. ~/.rubl402.env && uv run python -m evals.cashier_eval`. Модель {settings.llm_model}, ЮKassa — заглушка. Каждая фраза один раз в каждом из двух режимов."
    lines = [
        "# З1. Выбор пакета и ответы Кассира",
        "",
        metadata,
        "",
        f"Верный результат с моделью (включая запасной режим): {sum(r['actual'] for r in results)}/20. Без модели: {sum(r['baseline'] for r in results)}/20.",
        "16 запросов на пополнение и 4 вопроса поддержки. Инструмент выбирает покупатель, пакет или текст ответа — Кассир. Новый счёт с нулевым балансом для каждой фразы. Прайс demo_seller, одна справка 15 ₽. Для пополнения нужна одна справка.",
        "Сумма сверяется по результату Кассира и факту создания счёта. Ответ поддержки — по заранее заданному выражению в cashier_phrases.jsonl. Фразы синтетические; повторные выборки не проводились.",
        "",
        "| № | Запрос | Эталон | Модель | Правило | Инструменты модели |",
        "|---:|---|---|---|---|---|",
    ]
    for c, r in zip(cases, results, strict=True):
        expected = c.get("rub") or c["expect"]
        lines.append(
            f"| {r['n']} | {c['text']} | {expected} | {r['answer']} | {r['rule']} | {', '.join(r['tools']) or 'нет'} |"
        )
    (RESULTS / "cashier.md").write_text("\n".join(lines) + "\n")
    samples = [
        r
        for c, r in zip(cases, results, strict=True)
        if c["tool"] == "topup" and r["usage"]["requests"] and not r["usage"]["missing"]
    ]
    lines = [
        "# З2. Токены на одно пополнение",
        "",
        metadata,
        "",
        f"Пополнений с полным usage: {len(samples)}/16. Суммируются все ответы API за запрос, включая выбор инструмента и текст после выполнения.",
        "",
        "| № из З1 | Запросы API | Вход | Выход | Всего |",
        "|---:|---:|---:|---:|---:|",
    ]
    for r in samples:
        u = r["usage"]
        lines.append(
            f"| {r['n']} | {u['requests']} | {u['prompt_tokens']} | {u['completion_tokens']} | {u['total_tokens']} |"
        )
    if samples:
        tokens = [r["usage"]["total_tokens"] for r in samples]
        lines += [
            "",
            f"Среднее {statistics.mean(tokens):.1f} токена; максимум {max(tokens)}.",
        ]
        if settings.llm_model == "gpt-6-luna":
            costs = [
                (
                    r["usage"]["prompt_tokens"] * 0.10
                    + r["usage"]["completion_tokens"] * 0.50
                )
                * 83.3782
                / 1_000_000
                for r in samples
            ]
            lines += [
                f"Расчётная средняя цена {statistics.mean(costs):.5f} ₽; максимум {max(costs):.5f} ₽ за пополнение.",
                "Сценарий Standard short без скидок за кэш: (вход × $0,10 + выход × $0,50) / 1 млн × 83,3782 ₽/$. Списание по счёту провайдера не проверялось. [Тариф модели](https://developers.openai.com/api/docs/models/gpt-6-luna) · [Курс ЦБ на дату прогона](https://www.cbr.ru/scripts/XML_daily.asp?date_req=06/12/2026).",
            ]
    (RESULTS / "tokens.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
