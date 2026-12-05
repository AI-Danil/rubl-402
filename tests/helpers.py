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


class Clock:
    """Подставные часы: вызов возвращает время в секундах, advance сдвигает."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def age_payment(
    ledger: Ledger,
    payment_id: str | None = None,
    *,
    row_id: int | None = None,
    hours: float = 0,
    days: float = 0,
    minutes: float = 0,
) -> None:
    """Старит строку платежа: created_at уходит в прошлое на указанный срок."""
    if (payment_id is None) == (row_id is None):
        raise ValueError("нужен ровно один из payment_id и row_id")
    delta = timedelta(days=days, hours=hours, minutes=minutes)
    where, arg = (
        ("payment_id = ? OR paid_payment_id = ?", (payment_id, payment_id))
        if payment_id is not None
        else ("row_id = ?", (row_id,))
    )
    with ledger._tx() as db:
        old = db.execute(
            f"SELECT created_at FROM payments WHERE {where}", arg
        ).fetchone()
        if old is None:
            raise ValueError("нет такой строки платежа")
        moved = datetime.fromisoformat(old["created_at"]) - delta
        db.execute(
            f"UPDATE payments SET created_at = ? WHERE {where}",
            (moved.isoformat(timespec="microseconds"), *arg),
        )


def make_cashier(ledger: Ledger, yk, llm=None, **kw):
    """Кассир с прайсом тестов. llm=None — запасной режим без модели.

    Проверка ожидающего платежа — настоящие 10 секунд; часы подставные, если не
    переданы: тесты, которым нужна повторная проверка, двигают их сами.
    """
    from rubl402.cashier import Cashier

    kw.setdefault("clock", Clock())
    return Cashier(llm, yk, ledger, kw.pop("prices", make_prices()), "Тест", **kw)
