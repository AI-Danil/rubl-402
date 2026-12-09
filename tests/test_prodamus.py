"""Продамус: подпись, ссылка на оплату и уведомление об оплате в одиночном шлюзе.

Ожидаемые суммы выводятся из прайса и суммы счёта, а не из вывода кода.
Вектор подписи посчитан запуском официального Hmac.php (PHP 8.5), см.
tests/prodamus_vectors.json.
"""

import json
import re
import sqlite3
from pathlib import Path

import httpx2
import pytest
from fakes import FakeUpstream
from helpers import Clock, make_prices, make_settings
from saas_support import fixed

from rubl402 import prodamus
from rubl402.app import build_app
from rubl402.auth import hash_key
from rubl402.config import load_settings
from rubl402.demo.prodamus_stub import FORM_URL, SECRET, FakeProdamus
from rubl402.money import to_kopecks
from rubl402.saas.transport import checked_transport
from rubl402.yookassa import CreateRejected

VECTORS = json.loads(Path(__file__).with_name("prodamus_vectors.json").read_text())
PACKAGE = make_prices().package("p100")  # 100 ₽ = 10000 копеек
NOTIFY = "/pay/prodamus/notify"
HOST = "gw.example.test"


# --- подпись ------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(VECTORS["cases"]))
def test_signature_matches_the_reference_implementation(name):
    case = VECTORS["cases"][name]
    assert prodamus.canonical_json(case["data"]) == case["json"]
    assert prodamus.sign(case["data"], VECTORS["key"]) == case["sign"]
    assert prodamus.verify(case["data"], VECTORS["key"], case["sign"].upper())


def test_signature_ignores_key_order_and_number_types_but_not_values():
    data = {"b": "2", "a": {"y": "1", "x": ["p", "q"]}}
    shuffled = {"a": {"x": {"1": "q", "0": "p"}, "y": 1}, "b": 2}
    assert prodamus.sign(data, SECRET) == prodamus.sign(shuffled, SECRET)
    changed = {**data, "b": "3"}
    assert prodamus.sign(changed, SECRET) != prodamus.sign(data, SECRET)
    assert not prodamus.verify(data, SECRET, prodamus.sign(changed, SECRET))
    assert not prodamus.verify(data, "other-key-1234", prodamus.sign(data, SECRET))
    assert not prodamus.verify(data, SECRET, "")


def test_signature_refuses_floats_and_weak_keys():
    with pytest.raises(TypeError):
        prodamus.sign({"sum": 15.5}, SECRET)
    for weak in ("", "short", "has a space1234", "x" * 600):
        with pytest.raises(ValueError):
            prodamus.sign({"a": "1"}, weak)


@pytest.mark.parametrize(
    "url",
    [
        "http://shop.payform.ru/",
        "https://payform.ru/",
        "https://evil.example/",
        "https://shop.payform.ru.evil.example/",
        "https://evilpayform.ru/",
        "https://a.b.payform.ru/",
        "https://shop.payform.ru:8443/",
        "https://user:pw@shop.payform.ru/",
        "https://shop.payform.ru/pay",
        "https://shop.payform.ru/?x=1",
        "https://shop.payform.ru/#x",
        "ftp://shop.payform.ru/",
        "",
        "   ",
        "shop.payform.ru",
        None,
        12,
    ],
)
def test_form_url_must_be_https_payform(url):
    with pytest.raises(ValueError):
        prodamus.check_form_url(url)


def test_form_url_is_normalised():
    assert (
        prodamus.check_form_url("https://Shop.PayForm.ru") == "https://shop.payform.ru/"
    )
    assert (
        prodamus.check_form_url("https://shop.payform.ru/")
        == "https://shop.payform.ru/"
    )


# --- настройки -----------------------------------------------------------------


def test_environment_selects_the_provider(monkeypatch):
    for name in ("PAYMENT_PROVIDER", "PRODAMUS_FORM_URL", "PRODAMUS_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert load_settings().payment_provider == "yookassa"
    monkeypatch.setenv("PAYMENT_PROVIDER", "prodamus")
    monkeypatch.setenv("PRODAMUS_FORM_URL", FORM_URL)
    monkeypatch.setenv("PRODAMUS_SECRET_KEY", SECRET)
    settings = load_settings()
    assert settings.payment_provider == "prodamus"
    assert SECRET not in repr(settings)
    monkeypatch.setenv("PAYMENT_PROVIDER", "paypal")
    with pytest.raises(ValueError, match="PAYMENT_PROVIDER"):
        load_settings()


@pytest.mark.parametrize(
    ("changes", "word"),
    [
        ({"prodamus_secret_key": ""}, "секретный ключ"),
        ({"prodamus_secret_key": "short"}, "секретный ключ"),
        ({"prodamus_form_url": ""}, "payform.ru"),
        ({"prodamus_form_url": "http://shop.payform.ru/"}, "payform.ru"),
        ({"prodamus_form_url": "https://evil.example/"}, "payform.ru"),
        ({"public_host": ""}, "PUBLIC_HOST"),
        ({"topup_mode": "invoice"}, "payment"),
        ({"invoices_enabled": True}, "payment"),
    ],
)
def test_gateway_refuses_to_start_on_unsafe_prodamus_settings(tmp_path, changes, word):
    values = {
        "payment_provider": "prodamus",
        "prodamus_form_url": FORM_URL,
        "prodamus_secret_key": SECRET,
        "public_host": HOST,
        **changes,
    }
    with pytest.raises(ValueError, match=word):
        build_app(
            make_settings(tmp_path, **values),
            upstream=FakeUpstream(),
            prodamus_transport=FakeProdamus().transport(),
        )


# --- стенд ------------------------------------------------------------------------


class Env:
    def __init__(self, app, fake, clock):
        self.app, self.fake, self.clock = app, fake, clock
        self.ledger = app.state.ledger
        self._sources = 0

    def account(self, name="buyer"):
        return self.ledger.create_account(hash_key(name))

    async def invoice(self, account_id=None):
        """Выставляет счёт через Кассира; возвращает (order_id, копейки)."""
        account_id = account_id or self.account()
        self._sources += 1  # свой адрес на счёт: у Кассира предел созданий на адрес
        result = await self.app.state.cashier.create_topup(
            account_id, PACKAGE.id, source=f"198.51.100.{self._sources}"
        )
        assert result.url.startswith("https://payform.ru/")
        return result.payment_id, result.amount

    async def notify(self, body, headers, address="198.51.100.10"):
        transport = httpx2.ASGITransport(app=self.app, client=(address, 5000))
        async with httpx2.AsyncClient(
            transport=transport, base_url=f"https://{HOST}"
        ) as http:
            return await http.post(NOTIFY, content=body, headers=headers)

    async def pay(self, order_id, **kwargs):
        address = kwargs.pop("address", "198.51.100.10")
        body, headers = self.fake.notification(order_id, **kwargs)
        return await self.notify(body, headers, address)

    def balance(self, account_id):
        return self.ledger.balance(account_id)

    def kinds(self, kind):
        return [e for e in self.ledger.events(200) if e["kind"] == kind]

    def topups(self):
        return self.ledger._q("SELECT COUNT(*) AS n FROM entries WHERE kind='topup'")[
            0
        ]["n"]


@pytest.fixture
def env(tmp_path):
    fake, clock = FakeProdamus(), Clock()
    settings = make_settings(
        tmp_path,
        payment_provider="prodamus",
        prodamus_form_url=FORM_URL,
        prodamus_secret_key=SECRET,
        public_host=HOST,
    )
    app = build_app(
        settings,
        upstream=FakeUpstream(),
        monotonic=clock,
        prodamus_transport=fake.transport(),
    )
    yield Env(app, fake, clock)
    app.state.ledger.close()


# --- ссылка на оплату -------------------------------------------------------------


async def test_link_follows_the_prodamus_rules(env):
    order_id, amount = await env.invoice()
    assert amount == PACKAGE.amount
    request = env.fake.requests[0]
    assert re.fullmatch(r"r402-[0-9a-f]{32}", order_id)
    assert request["order_id"] == order_id and request["do"] == "link"
    product = request["products"]["0"]
    assert (product["price"], product["quantity"]) == ("100.00", "1")
    assert to_kopecks(product["price"]) == PACKAGE.amount
    assert request["urlNotification"] == f"https://{HOST}{NOTIFY}"
    assert env.ledger.payment(order_id).amount == PACKAGE.amount


async def test_link_carries_sys_so_that_the_notify_address_counts(env):
    # Справка Продамуса: urlNotification учитывается, только если передан sys;
    # для самописных систем значение пустое. Без поля уведомление не придёт,
    # и оплаченный счёт останется незачисленным.
    await env.invoice()
    assert env.fake.requests[0]["sys"] == ""


async def test_order_ids_are_not_guessable(env):
    ids = set()
    for n in range(5):
        order_id, _ = await env.invoice(env.account(f"b{n}"))
        ids.add(order_id)
    assert len(ids) == 5
    assert all(not re.search(r"(\d)\1{5}", i) for i in ids)


@pytest.mark.parametrize(
    "setup",
    [
        lambda f: setattr(f, "reply", "<html>Ошибка</html>"),
        lambda f: setattr(f, "reply", "http://payform.ru/abc/"),
        lambda f: setattr(f, "reply", "https://evil.example/abc/"),
        lambda f: setattr(f, "reply", "https://payform.ru.evil.example/a/"),
        lambda f: setattr(f, "reply", "https://payform.ru/a b/"),
        lambda f: setattr(f, "reply", "https://payform.ru/" + "a" * 5000),
        lambda f: setattr(f, "reply", ""),
        lambda f: setattr(f, "fail_with", 500),
        lambda f: setattr(f, "fail_with", 302),
        lambda f: setattr(f, "secret", "another-secret-1"),  # подпись не принята
    ],
)
async def test_bad_link_replies_leave_no_open_invoice(env, setup):
    account_id = env.account()
    setup(env.fake)
    with pytest.raises(CreateRejected):
        await env.app.state.cashier.create_topup(account_id, PACKAGE.id)
    assert env.ledger.open_payment(account_id) is None  # можно просить заново
    env.fake.reply = env.fake.fail_with = None
    env.fake.secret = SECRET
    assert (await env.invoice(account_id))[1] == PACKAGE.amount


async def test_link_request_goes_through_the_checked_transport():
    resolver = fixed("10.1.2.3")
    transport = checked_transport(FORM_URL, resolver=resolver)
    payments = prodamus.ProdamusPayments(
        FORM_URL, SECRET, f"https://{HOST}{NOTIFY}", transport=transport
    )
    with pytest.raises(CreateRejected):
        await payments.create_payment(PACKAGE.amount)
    assert resolver.calls == ["shop.payform.ru"]  # имя проверено, соединения нет
    await transport.close_for_real()


# --- зачисление --------------------------------------------------------------------


async def test_signed_notification_credits_exactly_the_invoice_once(env):
    account = env.account()
    order_id, amount = await env.invoice(account)
    assert env.balance(account) == 0
    first = await env.pay(order_id)
    assert (first.status_code, first.text) == (200, "success")
    assert env.balance(account) == amount == PACKAGE.amount
    # повтор того же и повтор с другим attempt: деньги не удваиваются
    again = await env.pay(order_id)
    third = await env.pay(order_id, extra={"attempt": "2"})
    assert again.status_code == third.status_code == 200
    assert env.balance(account) == PACKAGE.amount
    assert env.topups() == 1
    assert env.ledger.payment(order_id).credited


async def test_both_form_encodings_are_accepted(env):
    for urlencoded in (False, True):
        account = env.account(f"b{urlencoded}")
        order_id, _ = await env.invoice(account)
        response = await env.pay(order_id, urlencoded=urlencoded)
        assert response.status_code == 200
        assert env.balance(account) == PACKAGE.amount


@pytest.mark.parametrize("total", ["100", "100.0", "100.00", " 100.00 "])
async def test_amounts_equal_to_the_invoice_are_accepted(env, total):
    account = env.account()
    order_id, _ = await env.invoice(account)
    response = await env.pay(order_id, amount=total)
    assert response.status_code == 200
    assert env.balance(account) == PACKAGE.amount


@pytest.mark.parametrize(
    "total",
    [
        "99.99",
        "100.01",
        "0.00",
        "1000.00",
        "10000",
        "15.505",
        "1e2",
        "-100.00",
        "abc",
        "",
        "100,00",
        "100.",
        ".5",
        "١٠٠",
        "100.00.00",
        "NaN",
        "Infinity",
    ],
)
async def test_wrong_amount_or_garbage_is_an_incident_not_a_credit(env, total):
    account = env.account()
    order_id, _ = await env.invoice(account)
    for _ in range(3):  # Продамус повторяет: событие и уведомление одно
        response = await env.pay(order_id, amount=total)
        assert response.status_code == 409
    assert env.balance(account) == 0 and env.topups() == 0
    assert env.ledger.payment(order_id).status == "pending"
    assert len(env.kinds("prodamus_incident")) == 1
    assert len(env.ledger.unsent_notices()) == 1


async def test_wrong_amount_does_not_block_the_right_one(env):
    account = env.account()
    order_id, _ = await env.invoice(account)
    assert (await env.pay(order_id, amount="1.00")).status_code == 409
    assert (await env.pay(order_id)).status_code == 200
    assert env.balance(account) == PACKAGE.amount


async def test_bad_signature_is_refused_and_credits_nothing(env):
    account = env.account()
    order_id, _ = await env.invoice(account)
    response = await env.pay(order_id, secret="another-secret-1")
    assert response.status_code == 403
    body, headers = env.fake.notification(order_id)
    forged = body.replace(b"100.00", b"999.00")  # тело изменили после подписи
    assert (await env.notify(forged, headers)).status_code == 403
    headers_wrong_case = {k: v for k, v in headers.items() if k != "Sign"}
    assert (await env.notify(body, headers_wrong_case)).status_code == 400
    assert (await env.notify(body, {**headers, "Sign": "0" * 64})).status_code == 403
    assert (
        await env.notify(body, {**headers, "Sign": "я".encode() * 64})
    ).status_code == 403
    assert env.balance(account) == 0 and env.topups() == 0
    assert not env.ledger.payment(order_id).credited
    assert env.kinds("prodamus_incident") == [] and env.ledger.unsent_notices() == []
    assert len(env.kinds("prodamus_bad_signature")) == 1  # событие, а не поток


async def test_signature_check_covers_every_field(env):
    """Подписанное уведомление про чужую сумму нельзя «переиграть» полем-двойником."""
    account = env.account()
    order_id, _ = await env.invoice(account)
    body, headers = env.fake.notification(order_id, amount="1.00")
    # подпись верна для суммы 1.00; подменяем только order_num на чужой счёт
    other = env.account("other")
    other_id, _ = await env.invoice(other)
    swapped = body.replace(order_id.encode(), other_id.encode())
    assert (await env.notify(swapped, headers)).status_code == 403
    assert env.balance(account) == env.balance(other) == 0


async def test_unknown_order_of_ours_is_an_incident(env):
    response = await env.pay("r402-" + "0" * 32, amount="100.00")
    assert response.status_code == 409
    assert env.topups() == 0 and len(env.kinds("prodamus_incident")) == 1


async def test_orders_of_other_shop_sales_are_skipped_quietly(env):
    for number in ("A-1001", "", "r402-short", "R402-" + "0" * 32):
        response = await env.pay(number, amount="100.00")
        assert response.status_code == 200
    assert env.topups() == 0
    assert env.kinds("prodamus_incident") == [] and env.ledger.unsent_notices() == []


async def test_status_other_than_success_credits_nothing_and_can_still_be_paid(env):
    account = env.account()
    order_id, _ = await env.invoice(account)
    for status in ("order_canceled", "order_denied", "Success", "pending", ""):
        assert (await env.pay(order_id, status=status)).status_code == 200
    assert env.balance(account) == 0 and env.topups() == 0
    assert env.ledger.payment(order_id).status == "pending"
    assert (await env.pay(order_id)).status_code == 200
    assert env.balance(account) == PACKAGE.amount


async def test_payment_after_the_row_was_closed_is_an_incident(env):
    account = env.account()
    order_id, _ = await env.invoice(account)
    assert env.ledger.mark_payment(order_id, "canceled")  # платёж закрыт у шлюза
    response = await env.pay(order_id)
    assert response.status_code == 409
    assert env.balance(account) == 0 and env.topups() == 0


# --- границы маршрута ---------------------------------------------------------------


async def test_oversized_body_is_refused_before_anything_is_stored(env):
    order_id, _ = await env.invoice()
    body, headers = env.fake.notification(
        order_id, extra={"customer_extra": "я" * (prodamus.MAX_BODY + 1)}
    )
    assert (await env.notify(body, headers)).status_code == 413
    assert env.ledger.notifications("prodamus") == [] and env.topups() == 0

    # то же без честного Content-Length: тело идёт по частям
    async def chunks():
        yield body

    transport = httpx2.ASGITransport(app=env.app, client=("198.51.100.10", 5000))
    async with httpx2.AsyncClient(
        transport=transport, base_url=f"https://{HOST}"
    ) as http:
        response = await http.post(NOTIFY, content=chunks(), headers=headers)
    assert response.status_code == 413 and env.ledger.notifications("prodamus") == []


async def test_rate_limit_per_address(env):
    order_id, _ = await env.invoice()
    codes = [
        (
            await env.pay(order_id, secret="another-secret-1", address="203.0.113.5")
        ).status_code
        for _ in range(prodamus.NOTIFIES_PER_MINUTE_PER_ADDRESS + 3)
    ]
    assert codes.count(429) == 3 and set(codes) == {403, 429}
    # другой адрес не страдает, а минуту спустя окно свободно
    assert (await env.pay(order_id, address="203.0.113.6")).status_code == 200
    env.clock.advance(61)
    assert (
        await env.pay(order_id, secret="another-secret-1", address="203.0.113.5")
    ).status_code == 403


async def test_raw_body_is_stored_byte_for_byte_before_interpretation(env):
    garbage = b"\xff\xfe not a form \x00"
    response = await env.notify(
        garbage, {"Content-Type": "multipart/form-data; boundary=zz", "Sign": "ab"}
    )
    assert response.status_code == 400
    saved = env.ledger.notifications("prodamus")
    assert [row["body"] for row in saved] == [garbage]
    order_id, _ = await env.invoice()
    body, headers = env.fake.notification(order_id)
    await env.notify(body, headers)
    assert env.ledger.notifications("prodamus")[0]["body"] == body
    # журнал только дописывается: ни правки, ни удаления свежих строк
    with pytest.raises(sqlite3.IntegrityError):
        env.ledger._db.execute("UPDATE provider_notifications SET body = x'00'")
    with pytest.raises(sqlite3.IntegrityError):
        env.ledger._db.execute("DELETE FROM provider_notifications")


async def test_only_post_is_served(env):
    transport = httpx2.ASGITransport(app=env.app, client=("198.51.100.10", 5000))
    async with httpx2.AsyncClient(
        transport=transport, base_url=f"https://{HOST}"
    ) as http:
        assert (await http.get(NOTIFY)).status_code == 405
        assert (await http.put(NOTIFY, content=b"")).status_code == 405


async def test_secret_never_reaches_events_notices_or_pages(env):
    order_id, _ = await env.invoice()
    await env.pay(order_id, amount="1.00")
    await env.pay(order_id, secret="another-secret-1")
    texts = [e["text"] for e in env.ledger.events(200)]
    texts += [
        n.text if hasattr(n, "text") else str(n) for n in env.ledger.unsent_notices()
    ]
    assert texts and all(SECRET not in t for t in texts)
    assert SECRET not in repr(env.app.state.ledger.events(5))


def test_no_float_in_the_money_path():
    source = Path(prodamus.__file__).read_text()
    assert not re.search(r"\bfloat\(", source)
    assert not re.search(r"\bDecimal\b.*float", source)
