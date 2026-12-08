"""Заверение журнала квитанций во внешнем блокчейне через OpenTimestamps.

Цепочка хэшей доказывает, что из журнала ничего не вырезано, но владелец базы
может обрезать её с конца или переписать целиком своим же ключом. Хэш последней
квитанции, записанный в блокчейн Биткойна, это закрывает: позже предъявить другой
журнал на ту же дату нельзя.

Наружу уходят только 32 байта хэша. Сервер-календарь возвращает подтверждение;
вместе с телом квитанции оно сохраняется файлом .ots, который проверяет обычный
клиент OpenTimestamps без участия шлюза.
"""

from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx2

from rubl402.ledger import Ledger

# заголовок файла .ots: магическая строка, версия 1, метка «хэш файла — SHA-256»
_OTS_HEADER = (
    b"\x00OpenTimestamps\x00\x00Proof\x00\xbf\x89\xe2\xe8\x84\xe8\x92\x94\x01\x08"
)
MAX_PROOF_BYTES = 16384
TIMEOUT_S = 15.0
MAX_CALENDARS = 5


class AnchorError(Exception):
    """Ни один календарь не принял хэш."""


def parse_urls(name: str, raw: str) -> tuple[str, ...]:
    urls = tuple(part.strip().rstrip("/") for part in raw.split(",") if part.strip())
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username:
            raise ValueError(f"{name}: ожидаются адреса https через запятую")
    if not urls or len(urls) > MAX_CALENDARS:
        raise ValueError(f"{name}: ожидается от 1 до {MAX_CALENDARS} адресов")
    return urls


def ots_file(digest: bytes, proof: bytes) -> bytes:
    if len(digest) != 32:
        raise ValueError("ожидается хэш SHA-256")
    return _OTS_HEADER + digest + proof


class Stamper:
    def __init__(
        self, urls: tuple[str, ...], transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        self._urls = urls
        self._transport = transport

    async def stamp(self, digest: bytes) -> tuple[str, bytes]:
        """(узел календаря, подтверждение). Берётся первый ответивший календарь."""
        async with httpx2.AsyncClient(
            transport=self._transport, timeout=TIMEOUT_S, follow_redirects=False
        ) as http:
            for url in self._urls:
                try:
                    reply = await http.post(
                        f"{url}/digest",
                        content=digest,
                        headers={
                            "Accept": "application/vnd.opentimestamps.v1",
                            "User-Agent": "rubl402",
                        },
                    )
                except httpx2.HTTPError:
                    continue
                proof = reply.content
                if reply.status_code == 200 and 0 < len(proof) <= MAX_PROOF_BYTES:
                    return urlsplit(url).hostname or "", proof
        raise AnchorError


async def anchor_once(
    ledger: Ledger, stamper: Stamper, now: datetime, interval: timedelta
) -> int | None:
    """Заверить последнюю квитанцию, если после прошлого заверения появились новые
    и прошёл интервал. Возвращает номер заверенной квитанции или None."""
    head = ledger.receipt_head()
    if head is None:
        return None
    last = ledger.last_anchor()
    if last is not None and (
        last["seq"] >= head[0] or now - last["created_at"] < interval
    ):
        return None
    calendar, proof = await stamper.stamp(bytes.fromhex(head[1]))
    ledger.add_anchor(head[0], head[1], calendar, proof)
    return head[0]
