"""Продамус: подпись, ссылка на оплату и уведомление об оплате.

Протокол взят из справки Продамуса («Инструкция для самостоятельной интеграции
сервисов») и официального класса Hmac.php. Подпись повторяет PHP байт в байт:
значения приводятся к строкам, ключи сортируются вглубь, JSON пишется как
json_encode(JSON_UNESCAPED_UNICODE), то есть с экранированным «/». Вектор для
теста посчитан запуском самого Hmac.php (tests/prodamus_vectors.json).

Адаптер ProdamusPayments подставляется вместо клиента ЮKassa (тот же
протокол YooKassa из yookassa.py), поэтому Кассир и Ревизор о Продамусе не
знают. Опрос Продамуса невозможен: get_payment всегда отвечает «ждёт оплаты», а
деньги зачисляет только подписанное уведомление (handle_notification).
"""

import functools
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

import httpx2
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from rubl402.auth import RateLimiter, address_key
from rubl402.ledger import EventThrottle, Ledger
from rubl402.money import rub_text, to_kopecks, to_value
from rubl402.yookassa import (
    CreateRejected,
    InvoiceInfo,
    PaymentInfo,
    RefundInfo,
    YooKassaError,
)

NOTIFY_PATH = "/pay/prodamus/notify"
MIN_SECRET = 12  # настоящие ключи длиннее 60 знаков; короткое — опечатка
MAX_SECRET = 512
MAX_BODY = 16 * 1024  # настоящее уведомление — около килобайта
MAX_FIELDS = 100
MAX_DEPTH = 6
MAX_LINK_REPLY = 2048
LINK_TIMEOUT_S = 15.0
NOTIFIES_PER_MINUTE_PER_ADDRESS = 60
NOTIFIES_PER_MINUTE_ALL = 600
_FORM_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.payform\.ru")
_LINK_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)?payform\.ru")
_INT_KEY = re.compile(r"0|-?[1-9][0-9]{0,18}")
_FIELD = re.compile(r"([^\[\]]+)((?:\[[^\[\]]*\])*)")
_BRACKET = re.compile(r"\[([^\[\]]*)\]")
_ORDER = re.compile(r"r402-[0-9a-f]{32}")

MSG_SECRET = (
    f"секретный ключ Продамуса: от {MIN_SECRET} до {MAX_SECRET} знаков без пробелов"
)
MSG_FORM_URL = (
    "адрес платёжной страницы Продамуса: https://название.payform.ru/ без порта, "
    "пути и параметров"
)


class ProdamusError(YooKassaError):
    """Ошибка выдачи ссылки: платёж у Продамуса не оформлялся, повторять можно."""


# --- проверка настроек --------------------------------------------------------


def check_secret(secret: object) -> str:
    """Пустой или короткий ключ — отказ, а не «проверку пропустить»."""
    if (
        not isinstance(secret, str)
        or not (MIN_SECRET <= len(secret) <= MAX_SECRET)
        or not secret.isprintable()
        or any(c.isspace() for c in secret)
    ):
        raise ValueError(MSG_SECRET)
    return secret


def check_form_url(raw: object) -> str:
    """Только https и только <имя>.payform.ru; возвращает адрес в виде https://хост/."""
    if not isinstance(raw, str) or not raw.isprintable() or len(raw) > 200:
        raise ValueError(MSG_FORM_URL)
    try:
        url = httpx2.URL(raw.strip())
    except httpx2.InvalidURL:
        raise ValueError(MSG_FORM_URL) from None
    host = (url.host or "").lower()
    if (
        url.scheme != "https"
        or url.userinfo
        or url.port is not None
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or not _FORM_HOST.fullmatch(host)
    ):
        raise ValueError(MSG_FORM_URL)
    return f"https://{host}/"


def new_order_id() -> str:
    """Идентификатор счёта у Продамуса: непредсказуемый, по нему находится строка."""
    return "r402-" + secrets.token_hex(16)


# --- подпись -------------------------------------------------------------------


def _int_key(key: str) -> int | None:
    return int(key) if _INT_KEY.fullmatch(key) else None


def _compare_keys(a: str, b: str) -> int:
    """ksort(SORT_REGULAR) из PHP 8: целые ключи — числом, остальное — по байтам."""
    ia, ib = _int_key(a), _int_key(b)
    if ia is not None and ib is not None:
        return (ia > ib) - (ia < ib)
    ba, bb = a.encode(), b.encode()
    return (ba > bb) - (ba < bb)


_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "/": "\\/",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    " ": "\\u2028",
    " ": "\\u2029",
}


def _quote(text: str) -> str:
    out = ['"']
    for ch in text:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _as_mapping(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return {str(i): v for i, v in enumerate(value)}
    return None


def _scalar(value: object) -> str:
    if isinstance(value, float):
        raise TypeError("float в подписи запрещён: суммы идут строкой")
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else ""  # strval() из PHP
    return str(value)


def canonical_json(data: object) -> str:
    """Строка, которую Продамус подписывает: порядок ключей и экранирование как в PHP."""
    mapping = _as_mapping(data)
    if mapping is None:
        return _quote(_scalar(data))
    keys = sorted(mapping, key=functools.cmp_to_key(_compare_keys))
    if not keys:
        return "[]"
    if keys == [str(i) for i in range(len(keys))]:
        return "[" + ",".join(canonical_json(mapping[k]) for k in keys) + "]"
    return (
        "{" + ",".join(f"{_quote(k)}:{canonical_json(mapping[k])}" for k in keys) + "}"
    )


def sign(data: dict, secret: str) -> str:
    return hmac.new(
        check_secret(secret).encode("utf-8"),
        canonical_json(data).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify(data: dict, secret: str, given: str) -> bool:
    """Постоянное по времени сравнение; регистр подписи не важен (как в Hmac::verify)."""
    expected = sign(data, secret)
    return hmac.compare_digest(expected.encode(), given.strip().lower().encode())


# --- разбор формы -----------------------------------------------------------------


def nest_fields(pairs: list[tuple[str, str]]) -> dict:
    """Поля вида products[0][name] — во вложенный словарь, как это делает PHP.

    Повтор ключа перезаписывает прежнее значение, как в $_POST.
    """
    if len(pairs) > MAX_FIELDS:
        raise ValueError("слишком много полей")
    root: dict = {}
    for name, value in pairs:
        match = _FIELD.fullmatch(name)
        if match is None:
            root[name] = value
            continue
        path = [match.group(1), *_BRACKET.findall(match.group(2))]
        if len(path) > MAX_DEPTH:
            raise ValueError("слишком глубокая вложенность")
        node = root
        for step in path[:-1]:
            child = node.get(step)
            if not isinstance(child, dict):
                child = node[step] = {}
            node = child
        last = path[-1]
        if last == "":  # products[] — следующий свободный номер
            used = [n for k in node if (n := _int_key(k)) is not None]
            last = str(max(used) + 1 if used else 0)
        node[last] = value
    return root


# --- уведомление ---------------------------------------------------------------------


class NotificationError(ValueError):
    """Подписанное уведомление, которое не разобралось."""


class NotOurs(NotificationError):
    """Подписанное уведомление о заказе, который выставили не мы: страница
    Продамуса может принимать и другие оплаты владельца."""


@dataclass
class Notification:
    order_num: str
    amount: int  # копейки
    paid: bool


def parse_notification(fields: dict) -> Notification:
    """order_num — номер заказа на нашей стороне (то, что мы передали как order_id).

    Сумма идёт через Decimal в to_kopecks: «15.5» и «15.50» принимаются, «15.505»,
    «1e2», «-5», пустая строка и мусор — ValueError. Округления нет.
    """
    order, total, status = (
        fields.get("order_num"),
        fields.get("sum"),
        fields.get("payment_status"),
    )
    if not isinstance(order, str) or not _ORDER.fullmatch(order):
        raise NotOurs("order_num не похож на наш счёт")
    if not isinstance(status, str):
        raise NotificationError("нет payment_status")
    if not isinstance(total, str):
        raise NotificationError("нет суммы")
    return Notification(order, to_kopecks(total.strip()), status.strip() == "success")


@dataclass
class Reply:
    status: int
    text: str


OK = Reply(200, "success")


def _clip(text: str) -> str:
    return text[:40] if text.isprintable() else "?"


def _incident(ledger: Ledger, text: str, account_id: int | None) -> Reply:
    """Подписанное, но неприемлемое уведомление: событие и владельцу — один раз.

    Ключ — текст, а не тело: при повторах Продамус меняет поле attempt.
    """
    key = hashlib.sha256(text.encode()).hexdigest()
    if ledger.note_once("prodamus_incident", key):
        ledger.add_event("prodamus_incident", text, account_id)
        ledger.enqueue_notice(text)
    return Reply(409, "not accepted")


def settle_notification(ledger: Ledger, note: Notification) -> Reply:
    """Единственное место, где уведомление Продамуса становится деньгами.

    Зачисление только если строка наша, ждёт оплаты (pending) и сумма уведомления
    в копейках равна сумме счёта. Любое другое расхождение — инцидент без зачисления.
    """
    row = ledger.payment(note.order_num)
    if row is None or row.payment_id != note.order_num or row.kind != "payment":
        return _incident(
            ledger,
            f"Продамус: оплата неизвестного счёта {_clip(note.order_num)} на "
            f"{rub_text(note.amount)}: не зачислена, решает владелец.",
            None,
        )
    if not note.paid:
        # отказ или отмена у Продамуса: счёт остаётся ждать, на деньги не влияет
        if ledger.note_once("prodamus_not_paid", f"{note.order_num}:{note.paid}"):
            ledger.add_event(
                "prodamus_not_paid",
                f"Продамус: по счёту {row.row_id} пришёл статус без оплаты.",
                row.account_id,
            )
        return OK
    if row.credited:
        return OK  # повтор уведомления: деньги уже на балансе
    if row.status != "pending":
        return _incident(
            ledger,
            f"Продамус: счёт {row.row_id} оплачен, но закрыт и не зачислен "
            "(оплата пришла после отмены): решает владелец; вернуть платёж — "
            "в кабинете Продамуса.",
            row.account_id,
        )
    if note.amount != row.amount:
        return _incident(
            ledger,
            f"Продамус: по счёту {row.row_id} пришло {rub_text(note.amount)} при "
            f"сумме счёта {rub_text(row.amount)}: не зачислено, решает владелец; "
            "вернуть платёж — в кабинете Продамуса.",
            row.account_id,
        )
    try:
        credited = ledger.credit_payment(note.order_num, note.amount)
    except ValueError:
        credited = False
    after = ledger.payment_by_row(row.row_id)
    if credited:
        ledger.add_event(
            "prodamus_credited",
            f"Продамус: зачислено {rub_text(note.amount)} по счёту {row.row_id}.",
            row.account_id,
        )
        return OK
    if after is not None and after.credited:
        return OK  # параллельный повтор успел раньше
    return _incident(
        ledger,
        f"Продамус: счёт {row.row_id} оплачен, но не зачислен: решает владелец.",
        row.account_id,
    )


class _Replay:
    """Тело, уже прочитанное с пределом, для разбора формы средствами Starlette."""

    def __init__(self, raw: bytes) -> None:
        self._raw, self._sent = raw, False

    async def __call__(self):
        if self._sent:
            return {"type": "http.disconnect"}
        self._sent = True
        return {"type": "http.request", "body": self._raw, "more_body": False}


async def _read_limited(request: Request) -> bytes | None:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY:
        return None
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            return None
    return bytes(raw)


async def _fields(request: Request, raw: bytes) -> dict:
    form = await Request(request.scope, _Replay(raw)).form(
        max_files=0, max_fields=MAX_FIELDS, max_part_size=MAX_BODY
    )
    pairs = []
    for key, value in form.multi_items():
        if not isinstance(value, str):
            raise NotificationError("файлы в уведомлении не принимаются")
        pairs.append((key, value))
    return nest_fields(pairs)


def notify_route(secret: str, ledger: Ledger, clock) -> Route:
    """Маршрут уведомлений без ключа покупателя: защищён подписью.

    Порядок: предел частоты, размер, сырое тело в журнал, и только потом разбор.
    """
    check_secret(secret)
    per_address = RateLimiter(NOTIFIES_PER_MINUTE_PER_ADDRESS, 60, clock)
    overall = RateLimiter(NOTIFIES_PER_MINUTE_ALL, 60, clock)
    throttle = EventThrottle(ledger, 60, clock)

    async def endpoint(request: Request) -> Response:
        source = address_key(request.client.host if request.client else None)
        if not per_address.allow(source):
            return _reply(Reply(429, "too many"), {"Retry-After": "60"})
        if not overall.allow("all"):
            per_address.refund(source)
            return _reply(Reply(429, "too many"), {"Retry-After": "60"})
        raw = await _read_limited(request)
        if raw is None:
            return _reply(Reply(413, "too large"))
        given = request.headers.get("sign", "")
        ledger.save_notification("prodamus", source, given, raw)  # до любого разбора
        try:
            fields = await _fields(request, raw)
        except Exception:  # noqa: BLE001 - любой мусор вместо формы
            fields = None
        if fields is None or not given:
            throttle.event(
                "prodamus_bad_request", "Продамус: уведомление без формы или подписи."
            )
            return _reply(Reply(400, "bad request"))
        # подпись считается по тому, что прислали, всё, кроме заголовка Sign
        if not verify(fields, secret, given):
            throttle.event(
                "prodamus_bad_signature", "Продамус: уведомление с неверной подписью."
            )
            return _reply(Reply(403, "bad signature"))
        try:
            note = parse_notification(fields)
        except NotOurs:
            throttle.event(
                "prodamus_foreign_order",
                "Продамус: оплата заказа, который выставил не шлюз; пропущена.",
            )
            return _reply(OK)
        except ValueError as exc:
            return _reply(
                _incident(
                    ledger,
                    f"Продамус: подписанное уведомление не разобралось ({exc}): "
                    "не зачислено, решает владелец.",
                    None,
                )
            )
        return _reply(settle_notification(ledger, note))

    return Route(NOTIFY_PATH, endpoint, methods=["POST"])


def _reply(reply: Reply, headers: dict | None = None) -> PlainTextResponse:
    return PlainTextResponse(
        reply.text,
        status_code=reply.status,
        headers={"Cache-Control": "no-store", **(headers or {})},
    )


# --- выдача ссылки -----------------------------------------------------------------------


class ProdamusPayments:
    """Клиент платёжной страницы Продамуса в форме протокола YooKassa.

    create_payment — GET на страницу с do=link. Ссылка покупателю выдаётся только
    если ответ похож на ссылку payform.ru. Любой сбой — CreateRejected: оплатить
    нечего, потому что ссылки у покупателя нет.
    """

    last_skipped = 0

    def __init__(
        self,
        form_url: str,
        secret: str,
        notify_url: str,
        *,
        transport: httpx2.AsyncBaseTransport,
        product_name: str = "Пополнение баланса",
        demo_mode: bool = False,
    ) -> None:
        self._form_url = check_form_url(form_url)
        self._secret = check_secret(secret)
        self._notify_url = notify_url
        self._transport = transport
        self._name = product_name[:100]
        self._demo = demo_mode

    def __repr__(self) -> str:
        return f"ProdamusPayments({self._form_url!r})"

    def _query(self, order_id: str, amount: int) -> str:
        data = {
            "order_id": order_id,
            "do": "link",
            # Без sys Продамус не учитывает urlNotification: уведомление не
            # придёт, оплата не зачислится. Пусто — значение справки для
            # самописных систем; свой код интеграции выдаёт их поддержка.
            "sys": "",
            "products": [
                {"name": self._name, "price": to_value(amount), "quantity": "1"}
            ],
            "urlNotification": self._notify_url,
        }
        if self._demo:
            data["demo_mode"] = "1"
        data["signature"] = sign(data, self._secret)
        flat: list[tuple[str, str]] = []

        def walk(prefix: str, value: object) -> None:
            mapping = _as_mapping(value)
            if mapping is None:
                flat.append((prefix, _scalar(value)))
                return
            for key, item in mapping.items():
                walk(f"{prefix}[{key}]" if prefix else key, item)

        walk("", data)
        return urlencode(flat)

    async def create_payment(self, amount: int) -> PaymentInfo:
        order_id = new_order_id()
        url = f"{self._form_url}?{self._query(order_id, amount)}"
        try:
            async with (
                httpx2.AsyncClient(
                    transport=self._transport,
                    follow_redirects=False,
                    timeout=LINK_TIMEOUT_S,
                ) as http,
                http.stream("GET", url) as response,
            ):
                if response.status_code != 200:
                    raise ProdamusError("страница оплаты ответила отказом")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_LINK_REPLY:
                        raise ProdamusError("ответ страницы оплаты слишком большой")
        except ProdamusError as exc:
            raise CreateRejected(str(exc)) from None
        except Exception:  # noqa: BLE001 - сеть, DNS, запрет адреса: ссылки нет
            raise CreateRejected("страница оплаты недоступна") from None
        link = _read_link(bytes(body))
        return PaymentInfo(order_id, "pending", amount, link, "")

    async def get_payment(self, payment_id: str) -> PaymentInfo:
        """Опроса нет: «ждёт оплаты». Зачисляет только подписанное уведомление."""
        return PaymentInfo(payment_id, "pending", 0, None, "")

    async def get_payments_list(
        self,
        since: datetime,
        status: str | None = None,
        *,
        until: datetime | None = None,
    ) -> list[PaymentInfo]:
        return []

    async def get_refunds_list(
        self, since: datetime, *, until: datetime | None = None
    ) -> list[RefundInfo]:
        return []

    async def get_refund(self, refund_id: str) -> RefundInfo:
        raise CreateRejected("возвраты Продамуса шлюз не читает")

    async def create_invoice(
        self, amount: int, description: str, cart: list[dict], expires_at: datetime
    ) -> InvoiceInfo:
        raise CreateRejected("отдельные счета Продамус не поддерживает")

    async def get_invoice(self, invoice_id: str) -> InvoiceInfo:
        raise CreateRejected("отдельные счета Продамус не поддерживает")


def _read_link(body: bytes) -> str:
    try:
        text = body.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise CreateRejected("страница оплаты вернула не ссылку") from None
    try:
        url = httpx2.URL(text)
    except httpx2.InvalidURL:
        raise CreateRejected("страница оплаты вернула не ссылку") from None
    if (
        not text.isprintable()
        or any(c.isspace() for c in text)
        or url.scheme != "https"
        or url.userinfo
        or url.port is not None
        or not _LINK_HOST.fullmatch((url.host or "").lower())
    ):
        raise CreateRejected("страница оплаты вернула не ссылку")
    return text
