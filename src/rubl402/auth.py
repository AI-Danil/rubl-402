"""Ключи покупателей, источник запроса и ограничитель частоты."""

import hashlib
import ipaddress
import secrets
import time
from collections import deque
from collections.abc import Callable, Hashable

from rubl402.ledger import Ledger

MAX_KEYS = 10_000
KEY_PREFIX = "r402_"


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    """В базе хранится только хеш: утечка файла не раскрывает ключи."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def resolve(ledger: Ledger, authorization: str | None) -> int | None:
    """Единственная проверка ключа: счёт по «Bearer <ключ>» или None.

    Отозванный счёт, неизвестный ключ, пустой заголовок и чужая схема — None.
    """
    if not authorization:
        return None
    parts = authorization.split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        return None
    account_id = ledger.account_by_key_hash(hash_key(parts[1]))
    if account_id is None or ledger.account_revoked(account_id):
        return None
    return account_id


def address_key(raw: str | None) -> str:
    """Ключ источника для пределов.

    IPv4 как есть; ::ffff:a.b.c.d -> IPv4; остальной IPv6 -> сеть /48 (у одного
    абонента их миллионы, по адресу предел обходился бы бесплатно); всё
    нераспознанное — общий ключ "unknown", то есть самый строгий.
    """
    if not raw or not raw.strip():
        return "unknown"
    text = raw.strip().split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/48", strict=False))
    return str(ip)


class RateLimiter:
    """Скользящее окно. Ключ — счёт или адрес. Состояние в памяти процесса."""

    def __init__(
        self,
        limit: int = 120,
        window_s: float = 60,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_KEYS,
    ) -> None:
        if limit < 1 or window_s <= 0 or max_keys < 1:
            raise ValueError("limit, window_s и max_keys должны быть больше нуля")
        self._limit = limit
        self._window = window_s
        self._clock = clock
        self._max_keys = max_keys
        self._hits: dict[Hashable, deque[float]] = {}

    def _fresh(self, key: Hashable, now: float) -> deque[float] | None:
        hits = self._hits.get(key)
        if hits is None:
            return None
        while hits and now - hits[0] >= self._window:
            hits.popleft()
        if not hits:
            del self._hits[key]
            return None
        return hits

    def _sweep(self, now: float) -> None:
        for key in list(self._hits):
            self._fresh(key, now)
        # окно никого не освободило: вытесняем самые давние ключи, а не растём
        while len(self._hits) >= self._max_keys:
            del self._hits[next(iter(self._hits))]

    def allow(self, key: Hashable) -> bool:
        """Считает попытку; True — пропущена. Отклонённая попытка записи не создаёт."""
        now = self._clock()
        hits = self._fresh(key, now)
        if hits is None:
            if len(self._hits) >= self._max_keys:
                self._sweep(now)
            hits = self._hits.setdefault(key, deque())
        if len(hits) >= self._limit:
            return False
        hits.append(now)
        return True

    def full(self, key: Hashable) -> bool:
        """Только проверяет, записи не создаёт."""
        hits = self._fresh(key, self._clock())
        return hits is not None and len(hits) >= self._limit

    def refund(self, key: Hashable) -> None:
        """Возвращает последнюю записанную попытку: действие точно не состоялось."""
        hits = self._hits.get(key)
        if hits:
            hits.pop()
            if not hits:
                del self._hits[key]

    def __len__(self) -> int:
        return len(self._hits)
