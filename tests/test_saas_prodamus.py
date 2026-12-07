"""Режим сервиса и Продамус: кабинет, сквозной путь, изоляция продавцов, миграция."""

import re
import sqlite3
from datetime import UTC, datetime

import pytest
from helpers import serve_app
from saas_support import SECRET as SAAS_SECRET
from saas_support import seller_app
from test_saas_app import (
    PRICE_KOPECKS,
    PRICES,
    csrf_of,
    kopecks_of,
    running,
    slug_of,
)

from rubl402.demo.prodamus_stub import FORM_URL, FakeProdamus
from rubl402.money import to_kopecks
from rubl402.saas.crypto import TokenBox
from rubl402.saas.store import ControlDB

KEY_A = "key-of-seller-A"  # заглушки короче 16 знаков
KEY_B = "key-of-seller-B"
NOTIFY = "/pay/prodamus/notify"


@pytest.fixture
async def seller_base():
    async with serve_app(seller_app()) as base:
        yield base


def notify_url(page: str) -> str:
    return re.search(r'id="prodamus-notify-url">([^<]+)<', page).group(1)


async def enable(browser, secret=KEY_A, url=FORM_URL):
    page = await browser.cabinet()
    response = await browser.post(
        "/cabinet/payment",
        {"csrf": csrf_of(page), "mode": "prodamus", "pform": url, "psecret": secret},
    )
    assert response.status_code == 303, response.text
    return await browser.cabinet()


async def test_cabinet_saves_prodamus_and_shows_the_notification_address(
    tmp_path, seller_base
):
    fake = FakeProdamus(secret=KEY_A)
    async with running(tmp_path, seller_base, prodamus_transport=fake.transport()) as (
        app,
        site,
    ):
        browser = site()
        await browser.signup("a@example.com")
        await browser.connect(seller_base)
        page = await enable(browser)
        slug = app.db.gateway(1).slug
        assert notify_url(page).endswith(f"/s/{slug}{NOTIFY}")
        assert "Продамус" in page and "ключ сохранён" in page
        assert KEY_A not in page  # ключ обратно не показывается
        gateway = app.db.gateway(1)
        assert gateway.mode == "prodamus" and gateway.prodamus_form_url == FORM_URL
        assert KEY_A not in repr(gateway) and KEY_A not in repr(app.registry)
        assert app.db.prodamus_secret(gateway) == KEY_A
        # пустое поле оставляет сохранённый ключ
        await browser.post(
            "/cabinet/payment", {"csrf": csrf_of(page), "mode": "prodamus"}
        )
        assert app.db.prodamus_secret(app.db.gateway(1)) == KEY_A
        # ключа нет в открытом виде ни в одном файле данных
        for path in (tmp_path / "data").rglob("*"):
            if path.is_file():
                assert KEY_A.encode() not in path.read_bytes(), path


@pytest.mark.parametrize(
    "data",
    [
        {"pform": FORM_URL},  # нет ключа
        {"pform": FORM_URL, "psecret": ""},
        {"pform": FORM_URL, "psecret": "short"},
        {"pform": FORM_URL, "psecret": "has a space 1234"},
        {"pform": FORM_URL, "psecret": "x" * 600},
        {"pform": "http://shop.payform.ru/", "psecret": KEY_A},
        {"pform": "https://shop.payform.ru.evil.example/", "psecret": KEY_A},
        {"pform": "https://evil.example/", "psecret": KEY_A},
        {"pform": "https://shop.payform.ru:8443/", "psecret": KEY_A},
        {"pform": "", "psecret": KEY_A},
    ],
)
async def test_cabinet_refuses_weak_keys_and_foreign_pages(tmp_path, data):
    async with running(tmp_path) as (app, site):
        browser = site()
        page = await browser.signup("a@example.com")
        response = await browser.post(
            "/cabinet/payment", {"csrf": csrf_of(page), "mode": "prodamus", **data}
        )
        assert response.status_code == 400, data
        gateway = app.db.gateway(1)
        assert gateway.mode == "test" and not gateway.prodamus_secret_enc
        assert gateway.prodamus_form_url == ""


async def test_end_to_end_in_service_mode(tmp_path, seller_base):
    fake = FakeProdamus(secret=KEY_A)
    async with running(tmp_path, seller_base, prodamus_transport=fake.transport()) as (
        app,
        site,
    ):
        browser = site()
        await browser.signup("a@example.com")
        page = await browser.connect(seller_base)
        slug = slug_of(page)
        await enable(browser)
        issued = await browser.post("/cabinet/keys/new", {"csrf": csrf_of(page)})
        key = re.search(r'id="new-key">(r402_[^<]+)<', issued.text).group(1)
        async with browser.buyer(slug, key) as session:
            refused = await session.call_tool("company_check", {"inn": "7707083893"})
            assert refused.is_error and "payment_required" in refused.content[0].text
            topup = await session.call_tool("r402_topup", {"request": "оплатить"})
            link = re.search(
                r"https://payform\.ru/\S+?(?=[\s\"\\]|$)", topup.content[0].text
            )
            assert link is not None
        ((order_id, order),) = fake.orders.items()
        assert link.group(0) == order.link
        invoice = to_kopecks(order.amount)
        # Продамус зовёт адрес из кабинета; повтор проходит и не зачисляет второй раз
        body, headers = fake.notification(order_id)
        for _ in range(2):
            response = await browser.http.post(
                f"/s/{slug}{NOTIFY}", content=body, headers=headers
            )
            assert (response.status_code, response.text) == (200, "success")
        async with app.registry.acquire(1) as entry:
            assert entry.ledger.balance(1) == invoice
        async with browser.buyer(slug, key) as session:
            result = await session.call_tool("company_check", {"inn": "7707083893"})
            assert not result.is_error
        page = await browser.cabinet()
        assert kopecks_of(page, "revenue-total") == to_kopecks(
            PRICES["company_check"].replace(",", ".")
        )
        assert kopecks_of(page, "revenue-total") == PRICE_KOPECKS
        async with app.registry.acquire(1) as entry:
            assert entry.ledger.balance(1) == invoice - PRICE_KOPECKS


async def test_key_of_seller_a_does_not_work_at_the_address_of_seller_b(
    tmp_path, seller_base
):
    fake = FakeProdamus(secret=KEY_A)
    async with running(tmp_path, seller_base, prodamus_transport=fake.transport()) as (
        app,
        site,
    ):
        a, b = site("198.51.100.1"), site("198.51.100.2")
        await a.signup("a@example.com")
        await b.signup("b@example.com")
        page_a = await a.connect(seller_base, name="Лавка А")
        page_b = await b.connect(seller_base, name="Лавка Б")
        slug_a, slug_b = slug_of(page_a), slug_of(page_b)
        await enable(a, KEY_A)
        page_b = await enable(b, KEY_B)
        assert KEY_A not in page_b and KEY_B not in page_b
        assert app.db.prodamus_secret(app.db.gateway(2)) == KEY_B
        issued = await a.post("/cabinet/keys/new", {"csrf": csrf_of(page_a)})
        key = re.search(r'id="new-key">(r402_[^<]+)<', issued.text).group(1)
        async with a.buyer(slug_a, key) as session:
            await session.call_tool("r402_topup", {"request": "оплатить"})
        ((order_id, _),) = fake.orders.items()
        body, headers = fake.notification(order_id)  # подписано ключом А
        # на адрес Б: подпись не сходится, у А ничего не меняется
        wrong = await b.http.post(f"/s/{slug_b}{NOTIFY}", content=body, headers=headers)
        assert wrong.status_code == 403
        async with app.registry.acquire(1) as entry:
            assert entry.ledger.balance(1) == 0
        # подписано ключом Б, но счёт чужой: у Б инцидент, у А ничего
        forged_body, forged_headers = fake.notification(order_id, secret=KEY_B)
        incident = await b.http.post(
            f"/s/{slug_b}{NOTIFY}", content=forged_body, headers=forged_headers
        )
        assert incident.status_code == 409
        async with app.registry.acquire(1) as entry:
            assert entry.ledger.balance(1) == 0
        # а подписанное А и пришедшее к А — зачисляется
        right = await a.http.post(f"/s/{slug_a}{NOTIFY}", content=body, headers=headers)
        assert right.status_code == 200
        async with app.registry.acquire(1) as entry:
            assert entry.ledger.balance(1) > 0
        async with app.registry.acquire(2) as entry:
            assert entry.ledger.balance(1) == 0


async def test_notification_address_exists_only_for_prodamus_sellers(
    tmp_path, seller_base
):
    async with running(tmp_path, seller_base) as (_app, site):
        browser = site()
        await browser.signup("a@example.com")
        slug = slug_of(await browser.connect(seller_base))
        for path in (
            f"/s/{slug}{NOTIFY}",  # продавец в тестовом режиме
            f"/s/{'a' * 16}{NOTIFY}",  # нет такого продавца
            f"/s/{slug}/pay/other",
        ):
            response = await browser.http.post(path, content=b"x")
            assert response.status_code == 404, path


async def test_prodamus_seller_without_a_server_answers_503(tmp_path):
    async with running(tmp_path) as (app, site):
        browser = site()
        await browser.signup("a@example.com")
        await enable(browser)
        slug = app.db.gateway(1).slug
        response = await browser.http.post(f"/s/{slug}{NOTIFY}", content=b"x")
        assert response.status_code == 503


def test_old_control_db_is_migrated_and_keeps_its_data(tmp_path):
    path = tmp_path / "control.db"
    old = sqlite3.connect(path)
    old.executescript(
        """
        CREATE TABLE sellers (id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE CHECK (email = lower(email)),
            password_hash TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE sessions (token_hash TEXT PRIMARY KEY,
            seller_id INTEGER NOT NULL REFERENCES sellers(id),
            csrf TEXT NOT NULL, expires_at TEXT NOT NULL);
        CREATE TABLE gateways (seller_id INTEGER PRIMARY KEY REFERENCES sellers(id),
            slug TEXT NOT NULL UNIQUE, upstream_url TEXT NOT NULL DEFAULT '',
            upstream_token_enc TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'test' CHECK (mode IN ('test', 'yookassa')),
            yookassa_token_enc TEXT NOT NULL DEFAULT '',
            yookassa_token_saved_at TEXT NOT NULL DEFAULT '',
            seller_name TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
        INSERT INTO sellers VALUES (1, 'a@example.com', 'h', 'now');
        INSERT INTO gateways(seller_id, slug, upstream_url, mode, seller_name, updated_at)
            VALUES (1, 'abcdefghijklmnop', 'https://s.example/mcp', 'yookassa', 'Лавка', 'now');
        """
    )
    old.commit()
    old.close()
    db = ControlDB(path, TokenBox(SAAS_SECRET))
    gateway = db.gateway(1)
    assert (gateway.slug, gateway.upstream_url, gateway.mode, gateway.seller_name) == (
        "abcdefghijklmnop",
        "https://s.example/mcp",
        "yookassa",
        "Лавка",
    )
    now = datetime(2026, 12, 7, tzinfo=UTC)
    db.save_payment(
        1, "prodamus", None, now, prodamus_form_url=FORM_URL, prodamus_secret=KEY_A
    )
    assert (
        db.gateway(1).mode == "prodamus" and db.prodamus_secret(db.gateway(1)) == KEY_A
    )
    with pytest.raises(sqlite3.IntegrityError):
        db._db.execute("UPDATE gateways SET mode = 'bitcoin'")
    db.close()
    ControlDB(path, TokenBox(SAAS_SECRET)).close()  # повторное открытие не ломает
