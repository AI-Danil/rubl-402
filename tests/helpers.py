import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from rubl402.ledger import InsufficientFunds, Ledger
from rubl402.prices import Package, PriceList


def run_in_two_threads(fn: Callable[[int], Any]) -> list:
    """Запускает fn(0) и fn(1) через общий барьер; результаты по номеру потока."""
    barrier = threading.Barrier(2)
    results: list = [None, None]
    errors: list = []

    def work(i: int) -> None:
        try:
            barrier.wait(timeout=5)
            results[i] = fn(i)
        except BaseException as exc:  # noqa: BLE001 - передаём ошибку потока в основной
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    if errors:
        raise errors[0]
    return results


def try_charge(ledger: Ledger, account_id: int, amount: int) -> str:
    try:
        ledger.charge(account_id, amount, "search")
    except InsufficientFunds:
        return "insufficient"
    return "ok"


def hour_ago() -> datetime:
    return datetime.now(UTC) - timedelta(hours=1)


def register_payment(
    ledger: Ledger, account_id: int, payment_id: str, amount: int, url: str
) -> None:
    row = ledger.reserve_payment(account_id, amount)
    assert ledger.attach_payment(row, payment_id, url) is True


def make_prices() -> PriceList:
    return PriceList(
        tools={"search": 500, "company_check": 1500, "ping": 0},
        packages=[
            Package("p100", "100 ₽", 10000),
            Package("p300", "300 ₽", 30000),
            Package("p1000", "1000 ₽", 100000),
        ],
    )


def open_charges(ledger: Ledger) -> list[int]:
    """Номера открытых списаний прямым запросом к таблице."""
    rows = ledger._q("SELECT entry_id FROM open_charges ORDER BY entry_id")
    return [r["entry_id"] for r in rows]
