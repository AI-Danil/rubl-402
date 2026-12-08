"""Заверение журнала квитанций во внешнем блокчейне через OpenTimestamps.

Цепочка хэшей доказывает, что из журнала ничего не вырезано, но владелец базы
может обрезать её с конца или переписать целиком своим же ключом. Хэш последней
квитанции, записанный в блокчейн Биткойна, это закрывает: позже предъявить другой
журнал на ту же дату нельзя.

Наружу уходят только 32 байта хэша. Сервер-календарь возвращает подтверждение;
вместе с телом квитанции оно сохраняется файлом .ots, который проверяет обычный
клиент OpenTimestamps без участия шлюза.
"""

import asyncio
import ipaddress
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx2

from rubl402.demo.probe import ip_allowed
from rubl402.ledger import Ledger

# заголовок файла .ots: магическая строка, версия 1, метка «хэш файла — SHA-256»
_OTS_HEADER = (
    b"\x00OpenTimestamps\x00\x00Proof\x00\xbf\x89\xe2\xe8\x84\xe8\x92\x94\x01\x08"
)
MAX_PROOF_BYTES = 16384
TIMEOUT_S = 15.0
# Срок на весь обмен с одним календарём. TIMEOUT_S ограничивает одну операцию
# чтения, и календарь, отдающий по байту, укладывался бы в него бесконечно.
CALENDAR_DEADLINE_S = 30.0
MAX_CALENDARS = 5

# Формат отметки сверен с python-opentimestamps (core/timestamp.py, op.py,
# notary.py). Пределы те же, что там.
_UNARY_OPS = {0x02: 20, 0x03: 20, 0x08: 32, 0x67: 32}  # хэши: код → длина итога
_OP_REVERSE, _OP_HEXLIFY, _OP_APPEND, _OP_PREPEND = 0xF2, 0xF3, 0xF0, 0xF1
_MAX_MSG = 4096
_MAX_DEPTH = 256
_MAX_ATTESTATION = 8192
_MAX_URI = 1000
_ATT_PENDING = bytes.fromhex("83dfe30d2ef90c8e")
# подтверждения в блоке (Биткойн, Лайткойн): содержимое — высота блока
_ATT_BLOCK = (bytes.fromhex("0588960d73d71901"), bytes.fromhex("06869a0d73d71b45"))
_URI_CHARS = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._/:"
)
# имя, которое разрешатель прочтёт как IPv4: «127.1», «0x7f.0.0.1», «2130706433»
_NUMERIC_HOST = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)(?:\.(?:0x[0-9a-f]*|[0-9]+))*")


class AnchorError(Exception):
    """Ни один календарь не принял хэш."""


def parse_urls(name: str, raw: str) -> tuple[str, ...]:
    """Адреса календарей. Внутренние адреса не принимаются: шлюз сам ходит по
    этим адресам, и настройка не должна превращать его в средство обращения к
    внутренней сети. Имена в DNS здесь не разрешаются — проверяется написанное."""
    urls = tuple(part.strip().rstrip("/") for part in raw.split(",") if part.strip())
    for url in urls:
        try:
            parts = urlsplit(url)
            port = parts.port  # вне 0–65535 — ValueError
        except ValueError:
            raise ValueError(f"{name}: адрес не разобран, проверьте порт") from None
        if parts.scheme != "https" or not parts.hostname or parts.username:
            raise ValueError(f"{name}: ожидаются адреса https через запятую")
        if port == 0:
            raise ValueError(f"{name}: порт должен быть от 1 до 65535")
        if not _host_is_public(parts.hostname):
            raise ValueError(f"{name}: адреса внутренней сети не принимаются")
    if not urls or len(urls) > MAX_CALENDARS:
        raise ValueError(f"{name}: ожидается от 1 до {MAX_CALENDARS} адресов")
    return urls


def _host_is_public(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        return ip_allowed(ipaddress.ip_address(host))
    except ValueError:
        return not _NUMERIC_HOST.fullmatch(host)


def ots_file(digest: bytes, proof: bytes) -> bytes:
    if len(digest) != 32:
        raise ValueError("ожидается хэш SHA-256")
    return _OTS_HEADER + digest + proof


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data, self.pos = data, 0

    def take(self, count: int) -> bytes:
        if count < 0 or self.pos + count > len(self.data):
            raise ValueError("отметка оборвана")
        chunk = self.data[self.pos : self.pos + count]
        self.pos += count
        return chunk

    def byte(self) -> int:
        return self.take(1)[0]

    def varuint(self) -> int:
        value = shift = 0
        while True:
            b = self.byte()
            value |= (b & 0x7F) << shift
            if not b & 0x80:
                return value
            shift += 7
            if shift > 63:
                raise ValueError("слишком длинное число")

    def varbytes(self, limit: int, least: int = 0) -> bytes:
        size = self.varuint()
        if not least <= size <= limit:
            raise ValueError("недопустимая длина поля")
        return self.take(size)


def _attestation(reader: _Reader) -> None:
    tag = reader.take(8)
    payload = _Reader(reader.varbytes(_MAX_ATTESTATION))
    if tag == _ATT_PENDING:
        uri = payload.varbytes(_MAX_URI, 1)
        if not _URI_CHARS.issuperset(uri):
            raise ValueError("недопустимый адрес календаря в отметке")
    elif tag in _ATT_BLOCK:
        if payload.varuint() > 2**32 - 1:
            raise ValueError("недопустимая высота блока")
    else:
        # Эталонный клиент неизвестную метку пропускает; здесь это отказ: иначе
        # отметкой считались бы девять произвольных байт после нуля.
        raise ValueError("неизвестный вид подтверждения")
    if payload.pos != len(payload.data):
        raise ValueError("лишние байты в подтверждении")


def _timestamp(reader: _Reader, msg_len: int, depth: int) -> None:
    """Отметка: ветви через 0xff, в каждой — подтверждение (0x00) либо операция и
    за ней отметка её итога. Любая ветвь кончается подтверждением."""
    if depth > _MAX_DEPTH:
        raise ValueError("отметка слишком глубока")
    while True:
        tag = reader.byte()
        more = tag == 0xFF
        if more:
            tag = reader.byte()
        if tag == 0x00:
            _attestation(reader)
        else:
            if tag in _UNARY_OPS:
                result = _UNARY_OPS[tag]
            elif tag == _OP_REVERSE:
                result = msg_len
            elif tag == _OP_HEXLIFY:
                result = msg_len * 2
            elif tag in (_OP_APPEND, _OP_PREPEND):
                result = msg_len + len(reader.varbytes(_MAX_MSG, 1))
            else:
                raise ValueError("неизвестная операция")
            if result > _MAX_MSG:
                raise ValueError("итог операции слишком длинный")
            _timestamp(reader, result, depth + 1)
        if not more:
            return


def check_proof(proof: bytes) -> None:
    """ValueError, если байты — не отметка OpenTimestamps над хэшем SHA-256.

    Подлинность подтверждения здесь не проверяется (это делает `ots verify` по
    блокчейну); проверяется, что календарь ответил отметкой, а не страницей входа
    или сообщением прокси: иначе «журнал заверен» стояло бы над мусором.
    """
    if not 0 < len(proof) <= MAX_PROOF_BYTES:
        raise ValueError("недопустимый размер отметки")
    reader = _Reader(bytes(proof))
    _timestamp(reader, 32, 0)
    if reader.pos != len(reader.data):
        raise ValueError("лишние байты после отметки")


async def fetch_limited(
    http: httpx2.AsyncClient,
    method: str,
    url: str,
    *,
    limit: int,
    deadline: float,
    **kwargs,
) -> bytes:
    """Тело ответа 200 не длиннее limit и не дольше deadline секунд на всё.

    Читается потоком: превышение размера обрывает чтение сразу, а не после
    загрузки всего тела. Любой отказ — httpx2.HTTPError или TimeoutError.
    """
    if limit <= 0 or deadline <= 0:
        raise ValueError("предел размера и срок должны быть больше нуля")
    async with asyncio.timeout(deadline):
        async with http.stream(method, url, **kwargs) as reply:
            if reply.status_code != 200:
                raise httpx2.HTTPError("ответ не 200")
            body = bytearray()
            async for chunk in reply.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise httpx2.HTTPError("ответ слишком большой")
            return bytes(body)


class Stamper:
    def __init__(
        self, urls: tuple[str, ...], transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        self._urls = urls
        self._transport = transport

    async def stamp(self, digest: bytes) -> tuple[str, bytes]:
        """(узел календаря, подтверждение). Берётся первый календарь, ответивший
        отметкой; ответ, который отметкой не является, — отказ этого календаря."""
        async with httpx2.AsyncClient(
            transport=self._transport, timeout=TIMEOUT_S, follow_redirects=False
        ) as http:
            for url in self._urls:
                try:
                    proof = await fetch_limited(
                        http,
                        "POST",
                        f"{url}/digest",
                        limit=MAX_PROOF_BYTES,
                        deadline=CALENDAR_DEADLINE_S,
                        content=digest,
                        headers={
                            "Accept": "application/vnd.opentimestamps.v1",
                            "User-Agent": "rubl402",
                        },
                    )
                    check_proof(proof)
                except (httpx2.HTTPError, TimeoutError, ValueError, RecursionError):
                    continue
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
