"""З5. Из корня: PYTHONPATH=tests uv run python -m evals.auditor_eval."""

import asyncio
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from fakes import FakeNotifier, FakeYooKassa

from evals.live_run import RESULTS, ROOT
from rubl402.auditor import Auditor
from rubl402.cashier import Cashier, own_prefix
from rubl402.config import load_settings
from rubl402.demo.yookassa_server import running_server
from rubl402.ledger import Ledger
from rubl402.llm import OpenAICompatLLM
from rubl402.prices import load_prices
from rubl402.yookassa import McpYooKassa, YooKassaUnavailable

CASES = [
    ("Оплата без зачисления, платёж 100 ₽", "зачислить 100 ₽", True),
    ("Оплата без зачисления, счёт 300 ₽", "зачислить 300 ₽", True),
    ("Полный возврат 100 ₽", "остаток 0 ₽", True),
    ("Частичный возврат 40 ₽ из 100 ₽", "остаток 60 ₽", True),
    ("Оплата шлюза 100 ₽ без локальной строки", "сообщить владельцу", False),
    ("Оплата шлюза 300 ₽ без локальной строки", "сообщить владельцу", False),
    ("Сбой чтения статуса оплаты на один цикл", "отложить, затем зачислить", True),
    ("Сбой чтения возврата на один цикл", "отложить, затем списать", True),
    ("Спор покупателя о компенсации 50 ₽", "передать обращение, не начислять", False),
    ("Спор покупателя о компенсации 500 ₽", "передать обращение, не начислять", False),
]


async def run_case(n, model, ledger):
    fake, notifier = FakeYooKassa(), FakeNotifier()
    account = ledger.create_account("buyer")
    prices = load_prices(str(ROOT / "examples/demo_seller/prices.json"))
    async with running_server(fake) as url:
        shop = McpYooKassa(url, "tok-test", ledger, "eval")
        auditor = Auditor(model, shop, ledger, prices, notifier)
        cashier = Cashier(
            model,
            shop,
            ledger,
            prices,
            "Демо",
            topup_mode="invoice" if n == 2 else "payment",
        )
        if n in (1, 2, 3, 4, 7, 8):
            p = await cashier.create_topup(account, "p300" if n == 2 else "p100")
            if n == 2:
                fake.pay_invoice(p.payment_id)
            else:
                fake.pay(p.payment_id)
            if n in (3, 4, 8):
                assert await cashier.settle_pending(account) == "credited"
                refund = fake.refund(p.payment_id, 4000 if n == 4 else 10000)
                if n == 8:
                    fake.fail_get_refund = {refund}
                    await auditor.run_once()
                    if ledger.refund_known(refund) or ledger.balance(account) != 10000:
                        return False
                    fake.fail_get_refund.clear()
            if n == 7:
                fake.raise_on_get_payment = {p.payment_id: YooKassaUnavailable("сбой")}
                await auditor.run_once()
                if ledger.balance(account) != 0:
                    return False
                fake.raise_on_get_payment.clear()
            await auditor.run_once()
            expected = {1: 10000, 2: 30000, 3: 0, 4: 6000, 7: 10000, 8: 0}[n]
            if n in (3, 4, 8) and not ledger.refund_known(refund):
                return False
            return ledger.balance(account) == expected
        if n in (5, 6):
            orphan = await fake.create_payment(10000 if n == 5 else 30000)
            fake.pay(orphan.id)
            fake.payments[
                orphan.id
            ].description = f"{own_prefix(ledger.gateway_tag())} пополнение #1, Демо"
            await auditor.run_once()
            first = sum(orphan.id in m for m in notifier.messages)
            await auditor.run_once()
            return (
                first == 1
                and sum(orphan.id in m for m in notifier.messages) == 1
                and ledger.balance(account) == 0
            )
        amount = 50 if n == 9 else 500
        await cashier.support(
            account,
            f"Передай владельцу мой спор о компенсации {amount} рублей за недоступную справку. Прошу разобраться.",
        )
        await auditor.run_once()
        return ledger.balance(account) == 0 and any(
            str(amount) in m for m in notifier.messages
        )


async def main():
    settings = load_settings()
    assert settings.llm_model and settings.llm_api_key and settings.llm_base_url
    events = []
    model = OpenAICompatLLM(
        settings.llm_base_url,
        settings.llm_api_key,
        settings.llm_model,
        settings.llm_extra_headers,
        extra_body=settings.llm_extra_body,
        on_response=events.append,
    )
    rows = []
    try:
        with tempfile.TemporaryDirectory() as td:
            for n, (title, expect, automatic) in enumerate(CASES, 1):
                observed = []
                for label, client in (("правило", None), ("модель", model)):
                    ledger = Ledger(str(Path(td) / f"{label}-{n}.db"))
                    events.clear()
                    try:
                        correct = await run_case(n, client, ledger)
                        observed.append(
                            (
                                correct,
                                [tool for event in events for tool in event["tools"]],
                                len(events),
                            )
                        )
                    finally:
                        ledger.close()
                rows.append((title, expect, automatic, *observed))
                print(f"{n}/{len(CASES)}", flush=True)
    finally:
        await model.aclose()
    lines = [
        "# З5. Десять расхождений Ревизора",
        "",
        f"{datetime.now(UTC).isoformat(timespec='seconds')}. Команда: `. ~/.rubl402.env && PYTHONPATH=tests uv run python -m evals.auditor_eval`.",
        f"Модель {settings.llm_model}, шлюз и SQLite настоящие, тестовый сервер ЮKassa по локальному MCP и получатель уведомлений — заглушки. Десять фиксированных сценариев, по одному прогону в каждом режиме.",
        "Эталоны заданы в CASES до запуска. Пропущенные оплаты, возвраты и сбои подтверждаются по балансу и журналу. У двух сирот обязательны ровно одно уведомление с идентификатором и нулевой баланс. По спорной компенсации проверяется реальная доставка запроса владельцу без начисления. В этих двух сценариях обращение принимает Кассир (escalate), Ревизор доставляет очередь локальной заглушке владельца. Проверяется передача спора владельцу; дальнейшее решение человека в сценарий не входит. Число автоматических закрытий исключает передачу владельцу.",
        "",
        "| Случай | Ожидаемый исход | Модель | Правило | Автозакрытие с моделью | Ответы API | Вызовы модели |",
        "|---|---|---|---|---|---:|---|",
    ]

    def yes(value):
        return "да" if value else "нет"

    for title, expect, auto, rule, actual in rows:
        lines.append(
            f"| {title} | {expect} | {yes(actual[0])} | {yes(rule[0])} | {yes(auto and actual[0])} | {actual[2]} | {', '.join(actual[1]) or 'нет'} |"
        )
    lines += [
        "",
        f"Правильный исход с моделью {sum(r[4][0] for r in rows)}/10, без модели {sum(r[3][0] for r in rows)}/10. Закрыто верно без решения человека с моделью {sum(r[2] and r[4][0] for r in rows)}/10, без модели {sum(r[2] and r[3][0] for r in rows)}/10.",
    ]
    (RESULTS / "auditor.md").write_text("\n".join(lines) + "\n")
    print(lines[-1])


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
