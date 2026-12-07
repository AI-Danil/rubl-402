"""Заглушка Продамуса для тестов и локальной проверки: настоящих платежей нет.

Заглушка делает две вещи, которые делает платёжная страница: отвечает на
запрос do=link короткой ссылкой payform.ru (проверив подпись запроса) и умеет
собрать уведомление об оплате с верной подписью. Подпись считает prodamus.py:
независимая проверка алгоритма лежит в tests/prodamus_vectors.json.
"""

from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode

import httpx2

from rubl402.prodamus import _as_mapping, _scalar, nest_fields, sign, verify

FORM_URL = "https://shop.payform.ru/"
SECRET = "test-key-aaaa"  # заглушка, не настоящий ключ


@dataclass
class Order:
    order_id: str
    amount: str  # рубли строкой, как в ссылке: «15.50»
    notify_url: str
    link: str


class FakeProdamus:
    def __init__(self, form_url: str = FORM_URL, secret: str = SECRET) -> None:
        self.form_url = form_url
        self.secret = secret
        self.orders: dict[str, Order] = {}
        self.requests: list[dict] = []
        self.fail_with: int | None = None
        self.reply: str | None = None  # вместо ссылки, чтобы проверить отказ
        self._n = 0

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self._handle)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail_with is not None:
            return httpx2.Response(self.fail_with, text="error")
        if request.method != "GET" or f"https://{request.url.host}/" != self.form_url:
            return httpx2.Response(404, text="not found")
        fields = nest_fields(
            parse_qsl(request.url.query.decode(), keep_blank_values=True)
        )
        self.requests.append(fields)
        given = fields.pop("signature", "")
        if not verify(fields, self.secret, given):
            return httpx2.Response(200, text="Неверная подпись запроса")
        if fields.get("do") != "link":
            return httpx2.Response(400, text="do=link only")
        product = fields["products"]["0"]
        self._n += 1
        link = f"https://payform.ru/t{self._n:04d}/"
        self.orders[fields["order_id"]] = Order(
            fields["order_id"], product["price"], fields["urlNotification"], link
        )
        return httpx2.Response(200, text=self.reply if self.reply is not None else link)

    def notification(
        self,
        order_id: str,
        *,
        amount: str | None = None,
        status: str = "success",
        secret: str | None = None,
        urlencoded: bool = False,
        extra: dict | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        """Тело и заголовки уведомления, как их шлёт Продамус (multipart/form-data)."""
        order = self.orders.get(order_id)
        total = amount if amount is not None else (order.amount if order else "1.00")
        data = {
            "date": "2026-12-07T12:31:01+03:00",
            "order_id": "300155",
            "order_num": order_id,
            "domain": self.form_url.removeprefix("https://").rstrip("/"),
            "sum": total,
            "customer_extra": "тест",
            "payment_type": "Пластиковая карта Visa, MasterCard, МИР",
            "attempt": "1",
            "sys": "",
            "products": [
                {"name": "Пополнение баланса", "price": total, "quantity": "1"}
            ],
            "payment_status": status,
            "payment_status_description": "Успешная оплата"
            if status == "success"
            else "Нет оплаты",
            **(extra or {}),
        }
        headers = {"Sign": sign(data, secret or self.secret)}
        flat: list[tuple[str, str]] = []

        def walk(prefix: str, value: object) -> None:
            mapping = _as_mapping(value)
            if mapping is None:
                flat.append((prefix, _scalar(value)))
                return
            for key, item in mapping.items():
                walk(f"{prefix}[{key}]" if prefix else key, item)

        walk("", data)
        if urlencoded:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            return urlencode(flat).encode(), headers
        boundary = "r402boundary7d1f"
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            for name, value in flat
        ]
        body = ("".join(parts) + f"--{boundary}--\r\n").encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        return body, headers
