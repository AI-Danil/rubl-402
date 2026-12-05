"""Типы, о которых договариваются шлюз и Кассир. Сам Кассир — задача 6."""

from dataclasses import dataclass
from typing import Protocol


@dataclass
class TopupResult:
    payment_id: str
    url: str
    amount: int
    message: str
    # True: ожидавший платёж только что зачислен, новый не создавался, url пуст
    credited: bool = False


class TopupUnavailable(Exception):
    """Предел создания платежей исчерпан."""


class Settler(Protocol):
    async def settle_pending(
        self, account_id: int, *, source: str | None = None
    ) -> str:
        """'credited' | 'waiting' | 'checking' | 'canceled' | 'none' | 'unavailable'.

        Исключений не бросает.
        """

    async def topup(
        self,
        account_id: int,
        request: str,
        *,
        source: str | None = None,
        needed: int = 0,
    ) -> TopupResult:
        """needed — цена, на которой этот счёт последним получил «нужна оплата»."""

    async def support(
        self, account_id: int, message: str, *, source: str | None = None
    ) -> str: ...
