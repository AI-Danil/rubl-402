"""Режим сервиса: регистрация, кабинет, защита и сквозной путь покупателя."""

import re
from contextlib import asynccontextmanager

import httpx2
import pytest
from helpers import serve_app
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from saas_support import SECRET, examples_for, seller_app

from rubl402 import cli
from rubl402.demo.probe import MSG_FORBIDDEN
from rubl402.saas.web import SaasApp, parse_price

FORM = "application/x-www-form-urlencoded"
PASSWORD = "correct-horse-1"
PRICES = {"ping": "1", "company_check": "15,50"}  # рубли из формы
PRICE_KOPECKS = 1550
YK_TOKEN = "yk-secret-9"  # заглушка короче 16 знаков
UP_TOKEN = "up-secret-9"
HOSTS = {
    "metadata.test": ["169.254.169.254"],
    "internal.test": ["10.1.2.3"],
    "mapped.test": ["::ffff:10.0.0.1"],
}


async def resolver(host, port):
    return HOSTS.get(host, [host])


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def slug_of(html: str) -> str:
    return re.search(r"/s/([a-z0-9]+)/mcp", html).group(1)


def kopecks_of(html: str, element: str) -> int:
    return int(re.search(rf'id="{element}" data-kopecks="(\d+)"', html).group(1))


class Site:
    """Один «браузер»: свои cookie, свой адрес."""

    def __init__(self, app, address="198.51.100.7"):
        self.app = app
        self.http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app, client=(address, 5000)),
            base_url="http://localhost:8000",
            follow_redirects=False,
        )

    async def aclose(self):
        await self.http.aclose()

    async def post(self, path, data=None, **kwargs):
        if not data:  # пустая форма браузера всё равно несёт тип содержимого
            kwargs.setdefault("headers", {})["Content-Type"] = FORM
            return await self.http.post(path, content=b"", **kwargs)
        return await self.http.post(path, data=data, **kwargs)

    async def signup(self, email, password=PASSWORD):
        response = await self.post("/signup", {"email": email, "password": password})
        assert response.status_code == 303, response.text
        return await self.cabinet()

    async def cabinet(self):
        response = await self.http.get("/cabinet")
        assert response.status_code == 200, response.status_code
        return response.text

    async def connect(self, base, token="", name="Лавка", prices=PRICES):
        page = await self.cabinet()
        data = {
            "csrf": csrf_of(page),
            "url": base + "/mcp",
            "name": name,
            "token": token,
        }
        checked = await self.post("/cabinet/server/check", data)
        assert checked.status_code == 200, checked.text
        for tool in prices:
            assert f'name="p:{tool}"' in checked.text
        saved = await self.post(
            "/cabinet/server/save",
            {**data, **{f"p:{tool}": value for tool, value in prices.items()}},
        )
        assert saved.status_code == 303, saved.text
        return await self.cabinet()

    @asynccontextmanager
    async def buyer(self, slug, key, address="203.0.113.9"):
        url = f"http://localhost:8000/s/{slug}/mcp"
        transport = httpx2.ASGITransport(app=self.app, client=(address, 5000))
        async with (
            httpx2.AsyncClient(
                transport=transport, headers={"Authorization": f"Bearer {key}"}
            ) as http,
            streamable_http_client(url, http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            yield session


@asynccontextmanager
async def token_seller(tmp_path):
    """Продавец, которому нужен токен, и сервис рядом с ним."""
    async with (
        serve_app(seller_app(UP_TOKEN)) as base,
        running(tmp_path, base) as (app, site),
    ):
        yield base, app, site


@pytest.fixture
async def seller_base():
    async with serve_app(seller_app()) as base:
        yield base


@asynccontextmanager
async def running(tmp_path, base=None, **kwargs):
    app = SaasApp(
        tmp_path / "data",
        SECRET,
        examples=examples_for(base) if base else None,
        resolver=resolver,
        **kwargs,
    )
    sites = []
    async with app.lifespan():
        try:

            def site(address="198.51.100.7"):
                made = Site(app, address)
                sites.append(made)
                return made

            yield app, site
        finally:
            for made in sites:
                await made.aclose()


# --- запуск ---------------------------------------------------------------


def test_cli_refuses_to_start_without_a_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SAAS_SECRET_KEY", raising=False)
    assert cli.main(["saas", "--data-dir", str(tmp_path / "d")]) == cli.EXIT_FAIL
    assert "SAAS_SECRET_KEY" in capsys.readouterr().err
    assert not (tmp_path / "d" / "control.db").exists()


@pytest.mark.parametrize("secret", ["", "x" * 31])
def test_cli_refuses_empty_or_short_secret(tmp_path, monkeypatch, capsys, secret):
    monkeypatch.setenv("SAAS_SECRET_KEY", secret)
    assert cli.main(["saas", "--data-dir", str(tmp_path / "d")]) == cli.EXIT_FAIL
    assert "не короче 32" in capsys.readouterr().err


def test_cli_requires_public_host_for_non_local_bind(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SAAS_SECRET_KEY", SECRET)
    monkeypatch.delenv("PUBLIC_HOST", raising=False)
    args = ["saas", "--host", "0.0.0.0", "--data-dir", str(tmp_path / "d")]
    assert cli.main(args) == cli.EXIT_FAIL
    assert "PUBLIC_HOST" in capsys.readouterr().err


def test_app_constructor_refuses_short_secret(tmp_path):
    with pytest.raises(ValueError, match="SAAS_SECRET_KEY"):
        SaasApp(tmp_path, "short")


# --- регистрация и вход -----------------------------------------------------


async def test_pages_open_and_cabinet_needs_a_session(tmp_path):
    async with running(tmp_path) as (_, site):
        browser = site()
        for path, word in [
            ("/", "Зарегистрироваться"),
            ("/", "Войти"),
            ("/signup", "Регистрация"),
            ("/login", "Вход"),
        ]:
            page = await browser.http.get(path)
            assert page.status_code == 200 and word in page.text
        for path in ("/cabinet",):
            response = await browser.http.get(path)
            assert (
                response.status_code == 303 and response.headers["location"] == "/login"
            )
        response = await browser.post("/cabinet/payment", {"mode": "test"})
        assert response.status_code == 303 and response.headers["location"] == "/login"


async def test_repeated_email_and_weak_input_are_refused(tmp_path):
    async with running(tmp_path, signup_limit=50) as (app, site):
        await site().signup("Owner@Example.com")
        other = site("198.51.100.8")
        for email, password in [
            ("owner@example.com", PASSWORD),  # та же почта, регистр не помогает
            ("OWNER@example.com", PASSWORD),
            ("new@example.com", "short"),
            ("new@example.com", "x" * 201),
            ("not-an-email", PASSWORD),
            ("", ""),
        ]:
            response = await other.post(
                "/signup", {"email": email, "password": password}
            )
            assert response.status_code == 400
            assert "Не удалось зарегистрироваться" in response.text
            assert "set-cookie" not in response.headers
        count = app.db._db.execute("SELECT count(*) FROM sellers").fetchone()[0]
        assert count == 1
        assert (
            app.db._db.execute("SELECT email FROM sellers").fetchone()[0]
            == "owner@example.com"
        )


async def test_wrong_password_and_unknown_email_look_the_same(tmp_path):
    async with running(tmp_path) as (_, site):
        await site().signup("owner@example.com")
        browser = site("198.51.100.8")
        wrong = await browser.post(
            "/login", {"email": "owner@example.com", "password": "wrong-password"}
        )
        unknown = await browser.post(
            "/login", {"email": "nobody@example.com", "password": "wrong-password"}
        )
        assert wrong.status_code == unknown.status_code == 401
        assert wrong.text == unknown.text and "Неверная почта или пароль" in wrong.text
        assert "set-cookie" not in wrong.headers and "set-cookie" not in unknown.headers
        assert (await browser.http.get("/cabinet")).status_code == 303
        ok = await browser.post(
            "/login", {"email": " OWNER@example.com ", "password": PASSWORD}
        )
        assert (
            ok.status_code == 303
            and (await browser.http.get("/cabinet")).status_code == 200
        )


async def test_login_and_signup_are_rate_limited_per_address(tmp_path):
    async with running(tmp_path, signup_limit=3, login_limit=4) as (_, site):
        browser = site("198.51.100.20")
        codes = [
            (
                await browser.post(
                    "/login", {"email": "a@example.com", "password": "x" * 10}
                )
            ).status_code
            for _ in range(6)
        ]
        assert codes == [401, 401, 401, 401, 429, 429]
        codes = [
            (
                await browser.post(
                    "/signup", {"email": f"{i}@example.com", "password": "short"}
                )
            ).status_code
            for i in range(5)
        ]
        assert codes == [400, 400, 400, 429, 429]
        # другой адрес не страдает
        other = site("198.51.100.21")
        response = await other.post(
            "/login", {"email": "a@example.com", "password": "x" * 10}
        )
        assert response.status_code == 401


async def test_session_cookie_flags_and_only_hash_in_database(tmp_path):
    async with running(tmp_path) as (app, site):
        browser = site()
        response = await browser.post(
            "/signup", {"email": "a@example.com", "password": PASSWORD}
        )
        cookie = response.headers["set-cookie"]
        token = cookie.split(";")[0].split("=", 1)[1]
        assert "httponly" in cookie.lower() and "samesite=lax" in cookie.lower()
        assert "secure" not in cookie.lower()  # loopback по http
        stored = app.db._db.execute("SELECT token_hash FROM sessions").fetchone()[0]
        assert token not in stored and stored != token


async def test_session_cookie_is_secure_on_public_host(tmp_path):
    async with running(
        tmp_path, public_host="gate.example.test", bind_host="0.0.0.0"
    ) as (_, site):
        browser = site()
        response = await browser.http.post(
            "/signup",
            data={"email": "a@example.com", "password": PASSWORD},
            headers={
                "Host": "gate.example.test",
                "Origin": "https://gate.example.test",
            },
        )
        assert response.status_code == 303
        assert "secure" in response.headers["set-cookie"].lower()


async def test_logout_ends_the_session_and_needs_csrf(tmp_path):
    async with running(tmp_path) as (_, site):
        browser = site()
        page = await browser.signup("a@example.com")
        assert (await browser.post("/logout", {})).status_code == 403
        assert (await browser.http.get("/cabinet")).status_code == 200
        response = await browser.post("/logout", {"csrf": csrf_of(page)})
        assert response.status_code == 303
        assert (await browser.http.get("/cabinet")).status_code == 303


# --- запросы: CSRF, Host, Origin, размер ---------------------------------------


async def test_cabinet_posts_without_or_with_foreign_csrf_do_nothing(
    tmp_path, seller_base
):
    async with running(tmp_path, seller_base) as (app, site):
        owner, other = site(), site("198.51.100.8")
        page = await owner.signup("a@example.com")
        foreign = csrf_of(await other.signup("b@example.com"))
        assert csrf_of(page) != foreign
        url = seller_base + "/mcp"
        actions = [
            ("/cabinet/server/check", {"url": url, "name": "Лавка"}),
            ("/cabinet/server/save", {"url": url, "name": "Лавка", "p:ping": "1"}),
            ("/cabinet/payment", {"mode": "yookassa", "ytoken": YK_TOKEN}),
            ("/cabinet/keys/new", {}),
            ("/cabinet/keys/revoke", {"account": "1"}),
            ("/cabinet/pay", {"payment": "1"}),
            ("/logout", {}),
        ]
        for path, data in actions:
            assert (await owner.post(path, data)).status_code == 403, path
            assert (await owner.post(path, {**data, "csrf": ""})).status_code == 403, (
                path
            )
            assert (
                await owner.post(path, {**data, "csrf": foreign})
            ).status_code == 403, path
        gateway = app.db.gateway(1)
        assert gateway.upstream_url == "" and gateway.mode == "test"
        assert not gateway.yookassa_token_enc
        assert not app.registry.paths(1)[1].exists()
        assert (await owner.http.get("/cabinet")).status_code == 200  # не вышли


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://evil.example"},
        {"Origin": "https://localhost.evil.example"},
        {"Host": "evil.example"},
        {"Host": "localhost.evil.example:8000"},
    ],
)
async def test_foreign_origin_or_host_is_refused(tmp_path, headers):
    async with running(tmp_path) as (app, site):
        browser = site()
        response = await browser.http.post(
            "/signup",
            data={"email": "a@example.com", "password": PASSWORD},
            headers=headers,
        )
        assert response.status_code == 403
        assert app.db._db.execute("SELECT count(*) FROM sellers").fetchone()[0] == 0
        assert (
            await browser.http.get("/", headers={"Host": "evil.example"})
        ).status_code == 403


async def test_pages_let_the_browser_send_its_origin_with_forms(tmp_path):
    # При no-referrer браузер шлёт с формой «Origin: null», и регистрация из
    # настоящего браузера упиралась в 403. Разрешать null нельзя: его же шлёт
    # чужая страница из изолированного фрейма.
    async with running(tmp_path) as (app, site):
        browser = site()
        for path in ("/", "/signup", "/login"):
            page = await browser.http.get(path)
            assert page.headers["referrer-policy"] == "same-origin", path
        refused = await browser.http.post(
            "/signup",
            data={"email": "a@example.com", "password": PASSWORD},
            headers={"Origin": "null"},
        )
        assert refused.status_code == 403
        accepted = await browser.http.post(
            "/signup",
            data={"email": "a@example.com", "password": PASSWORD},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert accepted.status_code in (200, 303)
        assert app.db._db.execute("SELECT count(*) FROM sellers").fetchone()[0] == 1


async def test_oversized_and_wrong_type_bodies_are_refused(tmp_path):
    async with running(tmp_path) as (app, site):
        browser = site()
        big = {"email": "a@example.com", "password": PASSWORD, "x": "y" * 70_000}
        assert (await browser.post("/signup", big)).status_code == 413

        async def pieces():
            yield b"x" * 40_000
            yield b"y" * 40_000

        chunked = await browser.http.post(
            "/signup", content=pieces(), headers={"Content-Type": FORM}
        )
        assert chunked.status_code == 413
        json_body = await browser.http.post(
            "/signup", json={"email": "a@example.com", "password": PASSWORD}
        )
        assert json_body.status_code == 415
        assert app.db._db.execute("SELECT count(*) FROM sellers").fetchone()[0] == 0


async def test_errors_are_fixed_texts_and_input_is_not_reflected(tmp_path, seller_base):
    probe = '"><script>alert(1)</script>'
    async with running(tmp_path, seller_base) as (_, site):
        browser = site()
        page = await browser.signup("a@example.com")
        for path, data in [
            ("/signup", {"email": probe, "password": probe}),
            ("/login", {"email": probe, "password": probe}),
        ]:
            response = await site("198.51.100.99").post(path, data)
            assert probe not in response.text and "alert(1)" not in response.text
        data = {"csrf": csrf_of(page), "url": probe, "name": "Лавка"}
        response = await browser.post("/cabinet/server/check", data)
        assert response.status_code == 422 and "<script>" not in response.text
        assert "&lt;script&gt;" in response.text  # поле формы, экранировано
        assert "Traceback" not in response.text
        name = await browser.post(
            "/cabinet/server/check",
            {**data, "url": seller_base + "/mcp", "name": probe + "\x00" * 61},
        )
        assert "<script>" not in name.text and "Название продавца" in name.text


# --- сервер и прайс -----------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://localhost/mcp",
        "http://localhost:8080/mcp",
        "http://127.0.0.1:1/mcp",
        "http://10.0.0.5/mcp",
        "http://[::ffff:10.0.0.1]/mcp",
        "http://[::1]/mcp",
        "http://metadata.test/mcp",
        "http://internal.test/mcp",
        "http://mapped.test/mcp",
        "http://user:pass@example.com/mcp",
        "file:///etc/passwd",
        "ftp://example.com/mcp",
    ],
)
async def test_forbidden_server_addresses_are_refused_and_nothing_is_saved(
    tmp_path, seller_base, address
):
    async with running(tmp_path, seller_base) as (app, site):
        browser = site()
        page = await browser.signup("a@example.com")
        data = {"csrf": csrf_of(page), "url": address, "name": "Лавка", "p:ping": "1"}
        for path in ("/cabinet/server/check", "/cabinet/server/save"):
            response = await browser.post(path, data)
            assert response.status_code == 422, address
            assert (
                "Адрес не разрешён" in response.text or "Укажите адрес" in response.text
            )
        assert app.db.gateway(1).upstream_url == ""
        assert not app.registry.paths(1)[1].exists()
    assert MSG_FORBIDDEN


@pytest.mark.parametrize(
    "price",
    [
        "0",
        "0,00",
        "-1",
        "-0,5",
        "abc",
        "",
        "1e3",
        "15,555",
        "5000,01",
        "99999999",
        " ",
        "1 5",
    ],
)
async def test_bad_prices_are_refused_and_not_saved(tmp_path, seller_base, price):
    assert parse_price(price) is None
    async with running(tmp_path, seller_base) as (app, site):
        browser = site()
        page = await browser.signup("a@example.com")
        data = {
            "csrf": csrf_of(page),
            "url": seller_base + "/mcp",
            "name": "Лавка",
            "p:ping": "1",
            "p:company_check": price,
        }
        response = await browser.post("/cabinet/server/save", data)
        assert (
            response.status_code == 400 and "Цена каждого инструмента" in response.text
        )
        assert app.db.gateway(1).upstream_url == ""
        assert not app.registry.paths(1)[1].exists()
        missing = {k: v for k, v in data.items() if k != "p:company_check"}
        assert (await browser.post("/cabinet/server/save", missing)).status_code == 400


def test_prices_are_whole_kopecks():
    assert parse_price("15,50") == 1550 and parse_price("15.5") == 1550
    assert parse_price("15") == 1500 and parse_price(" 0,01 ") == 1
    assert parse_price("5000") == 500000 and parse_price("5000,01") is None


async def test_server_is_checked_and_prices_are_saved_in_kopecks(tmp_path, seller_base):
    async with running(tmp_path, seller_base) as (app, site):
        browser = site()
        page = await browser.signup("a@example.com")
        assert "Сервер ещё не указан" in page
        page = await browser.connect(seller_base)
        from rubl402.prices import load_prices

        saved = load_prices(str(app.registry.paths(1)[1]))
        assert saved.tools == {"ping": 100, "company_check": PRICE_KOPECKS}
        assert 'value="15,50"' in page and "Лавка" in page
        assert seller_base in page


# --- токены ---------------------------------------------------------------------


async def test_tokens_never_appear_in_files_or_pages(tmp_path):
    async with token_seller(tmp_path) as (base, app, site):
        browser = site()
        page = await browser.signup("a@example.com")
        data = {"csrf": csrf_of(page), "url": base + "/mcp", "name": "Лавка"}
        # без токена сервер не отвечает как MCP
        refused = await browser.post("/cabinet/server/check", data)
        assert refused.status_code == 422
        page = await browser.connect(base, token=UP_TOKEN)
        paid = await browser.post(
            "/cabinet/payment",
            {"csrf": csrf_of(page), "mode": "yookassa", "ytoken": YK_TOKEN},
        )
        assert paid.status_code == 303
        page = await browser.cabinet()
        # повторное сохранение с пустым токеном для того же адреса оставляет токен
        again = await browser.connect(base, token="")
        pages_seen = [refused.text, page, again, paid.text]
        for secret in (YK_TOKEN, UP_TOKEN):
            assert all(secret not in text for text in pages_seen)
        assert "токен сервера сохранён" in page and "токен сохранён" in page
        app.db._db.execute("PRAGMA wal_checkpoint(FULL)")
        blob = b"".join(
            p.read_bytes() for p in (tmp_path / "data").rglob("*") if p.is_file()
        )
        for secret in (YK_TOKEN, UP_TOKEN):
            assert secret.encode() not in blob
        gateway = app.db.gateway(1)
        assert app.db.upstream_token(gateway) == UP_TOKEN
        assert YK_TOKEN not in repr(gateway) and YK_TOKEN not in repr(app.registry)
        # новый адрес не получает сохранённый токен
        page = await browser.cabinet()
        other = await browser.post(
            "/cabinet/server/check",
            {"csrf": csrf_of(page), "url": base + "/mcp?x=1", "name": "Лавка"},
        )
        assert other.status_code == 422


async def test_yookassa_mode_needs_a_token_and_bad_tokens_are_refused(
    tmp_path, seller_base
):
    async with running(tmp_path, seller_base) as (app, site):
        browser = site()
        page = await browser.signup("a@example.com")
        csrf = csrf_of(page)
        assert "ТЕСТОВЫЙ РЕЖИМ" in page
        for data in [
            {"mode": "yookassa"},
            {"mode": "yookassa", "ytoken": "short"},
            {"mode": "yookassa", "ytoken": "has space in it"},
            {"mode": "yookassa", "ytoken": "x" * 600},
            {"mode": "bitcoin", "ytoken": YK_TOKEN},
            {"mode": ""},
        ]:
            response = await browser.post("/cabinet/payment", {"csrf": csrf, **data})
            assert response.status_code == 400, data
        gateway = app.db.gateway(1)
        assert gateway.mode == "test" and not gateway.yookassa_token_enc
        ok = await browser.post(
            "/cabinet/payment", {"csrf": csrf, "mode": "yookassa", "ytoken": YK_TOKEN}
        )
        assert ok.status_code == 303
        page = await browser.cabinet()
        assert "ТЕСТОВЫЙ РЕЖИМ:" not in page and "Включён режим ЮKassa" in page
        assert "токен сохранён" in page and YK_TOKEN not in page
        # пустое поле оставляет сохранённый токен, возврат в тест не стирает его
        await browser.post("/cabinet/payment", {"csrf": csrf, "mode": "test"})
        await browser.post("/cabinet/payment", {"csrf": csrf, "mode": "yookassa"})
        assert app.db.yookassa_token(app.db.gateway(1)) == YK_TOKEN


async def test_yookassa_mode_builds_the_gateway_with_invoice_topups(
    tmp_path, seller_base
):
    async with running(tmp_path, seller_base) as (app, site):
        browser = site()
        await browser.signup("a@example.com")
        page = await browser.connect(seller_base)
        await browser.post(
            "/cabinet/payment",
            {"csrf": csrf_of(page), "mode": "yookassa", "ytoken": YK_TOKEN},
        )
        page = await browser.cabinet()
        assert "/s/" in page and "Оплатить (тест)" not in page
        async with app.registry.acquire(1) as entry:
            assert entry.settings.topup_mode == "invoice"
            assert entry.settings.yookassa_mcp_token == YK_TOKEN
            assert YK_TOKEN not in repr(entry.settings)


# --- изоляция и шлюз --------------------------------------------------------------


async def test_unknown_slug_and_foreign_paths_are_404(tmp_path, seller_base):
    async with running(tmp_path, seller_base) as (_app, site):
        browser = site()
        await browser.signup("a@example.com")
        page = await browser.connect(seller_base)
        slug = slug_of(page)
        for path in [
            "/s/aaaaaaaaaaaaaaaa/mcp",
            "/s/short/mcp",
            "/s/../mcp",
            "/s/",
            "/s",  # не наш префикс
            f"/s/{slug}/keys",
            f"/s/{slug}/panel",
            f"/s/{slug}/",
            f"/s/{slug}/mcp/extra",
            f"/s/{slug.upper()}/mcp",
        ]:
            for method in ("GET", "POST"):
                response = await browser.http.request(method, path)
                assert response.status_code in (404, 405) or path == "/s", (
                    method,
                    path,
                )
                if path.startswith("/s/"):
                    assert response.status_code == 404, (method, path)
        # настоящий адрес без ключа — 401 от самого шлюза
        response = await browser.http.post(f"/s/{slug}/mcp", json={})
        assert response.status_code == 401


async def test_gateway_without_configuration_answers_503(tmp_path):
    async with running(tmp_path) as (app, site):
        browser = site()
        await browser.signup("a@example.com")
        slug = app.db.gateway(1).slug
        response = await browser.http.post(f"/s/{slug}/mcp", json={})
        assert response.status_code == 503 and "не настроен" in response.text


async def test_paid_call_in_service_carries_a_verifiable_receipt(tmp_path, seller_base):
    from rubl402 import receipts

    async with running(tmp_path, seller_base) as (_app, site):
        a = site("198.51.100.1")
        await a.signup("a@example.com")
        page = await a.connect(seller_base, name="Лавка А")
        slug = slug_of(page)
        issued = await a.post("/cabinet/keys/new", {"csrf": csrf_of(page)})
        key = re.search(r'id="new-key">(r402_[^<]+)<', issued.text).group(1)
        async with a.buyer(slug, key) as session:
            await session.call_tool("r402_topup", {"request": "оплатить вызовы"})
        page = await a.cabinet()
        row = re.search(r'name="payment" value="(\d+)"', page).group(1)
        await a.post("/cabinet/pay", {"csrf": csrf_of(page), "payment": row})
        async with a.buyer(slug, key) as session:
            result = await session.call_tool("company_check", {"inn": "7707083893"})
        keys = (await a.http.get(receipts.KEYS_PATH)).json()
        receipt = result.meta[receipts.META_KEY]
        assert receipts.verify(receipt, keys) is True
        assert receipt["body"]["amount_kopecks"] == PRICE_KOPECKS
        assert SECRET not in str(keys)
        # продавец видит квитанцию в кабинете, покупатель чужого продавца — нет
        page = await a.cabinet()
        assert 'id="receipts-count">1<' in page and "сходятся" in page
        assert "НЕ сходятся" not in page and receipts.KEYS_PATH in page


async def test_two_sellers_are_isolated(tmp_path, seller_base):
    async with running(tmp_path, seller_base) as (app, site):
        a, b = site("198.51.100.1"), site("198.51.100.2")
        await a.signup("a@example.com")
        page_b = await b.signup("b@example.com")
        page_a = await a.connect(seller_base, name="Лавка А")
        page_b = await b.connect(seller_base, name="Лавка Б")
        slug_a, slug_b = slug_of(page_a), slug_of(page_b)
        assert slug_a != slug_b and "Лавка А" not in page_b and "Лавка Б" not in page_a
        # у А выпущен ключ и оплачен вызов
        issued = await a.post("/cabinet/keys/new", {"csrf": csrf_of(page_a)})
        key_a = re.search(r'id="new-key">(r402_[^<]+)<', issued.text).group(1)
        async with a.buyer(slug_a, key_a) as session:
            await session.call_tool("r402_topup", {"request": "оплатить вызовы"})
        page_a = await a.cabinet()
        row = re.search(r'name="payment" value="(\d+)"', page_a).group(1)
        assert (
            await a.post("/cabinet/pay", {"csrf": csrf_of(page_a), "payment": row})
        ).status_code == 303
        async with a.buyer(slug_a, key_a) as session:
            result = await session.call_tool("company_check", {"inn": "7707083893"})
            assert not result.is_error
        page_a, page_b = await a.cabinet(), await b.cabinet()
        assert kopecks_of(page_a, "revenue-total") == PRICE_KOPECKS
        assert kopecks_of(page_b, "revenue-total") == 0
        assert (
            key_a not in page_b and key_a not in page_a
        )  # ключ второй раз не показывается
        assert "№ 1" in page_a and "№ 1" not in page_b
        # ключ А не принимается шлюзом Б
        response = await b.http.post(
            f"/s/{slug_b}/mcp", json={}, headers={"Authorization": f"Bearer {key_a}"}
        )
        assert response.status_code == 401
        # Б не может отозвать «счёт № 1» А и не может оплатить его счёт
        csrf_b = csrf_of(page_b)
        revoke = await b.post("/cabinet/keys/revoke", {"csrf": csrf_b, "account": "1"})
        assert revoke.status_code == 404
        pay = await b.post("/cabinet/pay", {"csrf": csrf_b, "payment": row})
        assert pay.status_code == 404
        async with a.buyer(slug_a, key_a) as session:  # ключ А жив
            assert not (await session.call_tool("ping", {})).is_error
        # журналы лежат в разных файлах
        ledger_a, ledger_b = app.registry.paths(1)[0], app.registry.paths(2)[0]
        assert ledger_a != ledger_b and ledger_a.is_file() and ledger_b.is_file()
        async with app.registry.acquire(2) as entry_b:
            assert entry_b.ledger.accounts() == []
        # А отзывает свой ключ — шлюз его больше не принимает
        page_a = await a.cabinet()
        revoked = await a.post(
            "/cabinet/keys/revoke", {"csrf": csrf_of(page_a), "account": "1"}
        )
        assert revoked.status_code == 303
        denied = await a.http.post(
            f"/s/{slug_a}/mcp", json={}, headers={"Authorization": f"Bearer {key_a}"}
        )
        assert denied.status_code == 401


# --- сквозной путь ----------------------------------------------------------------


async def test_end_to_end_in_test_mode(tmp_path, seller_base):
    async with running(tmp_path, seller_base) as (app, site):
        browser = site()
        await browser.signup("owner@example.com")
        page = await browser.connect(seller_base)
        assert "ТЕСТОВЫЙ РЕЖИМ" in page and "Ключей пока нет" in page
        slug = slug_of(page)
        assert (
            f"http://localhost:8000/s/{slug}/mcp" not in page
        )  # база берётся из настроек запуска
        assert f"{app.base}/s/{slug}/mcp" in page
        assert kopecks_of(page, "revenue-total") == 0

        issued = await browser.post("/cabinet/keys/new", {"csrf": csrf_of(page)})
        assert issued.status_code == 200
        key = re.search(r'id="new-key">(r402_[^<]+)<', issued.text).group(1)
        assert f"Bearer {key}" in issued.text  # готовый фрагмент настройки
        assert key not in await browser.cabinet()  # второй раз ключ не виден

        async with browser.buyer(slug, key) as session:
            tools = {t.name for t in (await session.list_tools()).tools}
            assert {"ping", "company_check"} <= tools
            denied = await session.call_tool("company_check", {"inn": "7707083893"})
            assert denied.structured_content["error"] == "payment_required"
            assert denied.structured_content["price_kopecks"] == PRICE_KOPECKS
            assert denied.structured_content["balance_kopecks"] == 0
            topup = await session.call_tool(
                "r402_topup", {"request": "оплатить вызовы company_check"}
            )
            assert topup.structured_content.get("payment_url")

        page = await browser.cabinet()
        assert kopecks_of(page, "revenue-total") == 0
        assert "Оплатить (тест)" in page
        row = re.search(r'name="payment" value="(\d+)"', page).group(1)
        paid = await browser.post(
            "/cabinet/pay", {"csrf": csrf_of(page), "payment": row}
        )
        assert (
            paid.status_code == 303 and paid.headers["location"] == "/cabinet?ok=paid"
        )
        again = await browser.post(
            "/cabinet/pay", {"csrf": csrf_of(page), "payment": row}
        )
        assert again.status_code == 404  # второй раз тот же счёт не оплатить
        # Деньги зачисляются при следующем вызове покупателя. До него кабинет
        # не должен предлагать оплатить уже оплаченный счёт ещё раз.
        waiting = await browser.cabinet()
        assert "Оплатить (тест)" not in waiting
        assert "оплачен, зачислится при следующем вызове покупателя" in waiting

        async with browser.buyer(slug, key) as session:
            result = await session.call_tool("company_check", {"inn": "7707083893"})
            assert not result.is_error and "ИНН 7707083893" in result.content[0].text
        page = await browser.cabinet()
        assert kopecks_of(page, "revenue-total") == PRICE_KOPECKS
        assert "Счетов в ожидании нет" in page


async def test_saved_server_token_goes_only_to_the_address_it_was_saved_for(tmp_path):
    async with token_seller(tmp_path) as (base, app, site):
        browser = site()
        await browser.signup("a@example.com")
        await browser.connect(base, token=UP_TOKEN)
        gateway = app.db.gateway(1)
        same = app._token_for(gateway, base + "/mcp", "")
        assert same == (UP_TOKEN, None)  # оставить сохранённый
        for other in (base + "/other", "http://example.org/mcp", "мусор"):
            assert app._token_for(gateway, other, "") == ("", "")  # стереть
        assert app._token_for(gateway, "http://example.org/mcp", "new-tok-1") == (
            "new-tok-1",
            "new-tok-1",
        )


async def test_cabinet_checks_signatures_outside_the_event_loop(
    tmp_path, seller_base, monkeypatch
):
    import asyncio
    import threading
    import time

    from rubl402.saas import web

    real = web.panel_payload
    seen = {"threads": set(), "slow": False}

    def slow(*args, **kwargs):
        seen["threads"].add(threading.current_thread())
        if seen["slow"]:
            time.sleep(0.6)  # как холодная проверка двадцати квитанций
        return real(*args, **kwargs)

    monkeypatch.setattr(web, "panel_payload", slow)
    async with running(tmp_path, seller_base) as (_app, site):
        a, other = site("198.51.100.1"), site("198.51.100.2")
        await a.signup("a@example.com")
        await a.connect(seller_base)
        seen["slow"] = True

        async def waited():
            await asyncio.sleep(0.1)  # кабинет уже ушёл считать
            started = time.monotonic()
            assert (await other.http.get("/login")).status_code == 200
            return time.monotonic() - started

        page, wait = await asyncio.gather(a.cabinet(), waited())
        assert 'id="receipts-count"' in page
        # чужой продавец не ждёт, пока считаются подписи этого кабинета
        assert wait < 0.4, wait
        assert threading.main_thread() not in seen["threads"] - {None}


async def test_cabinet_shows_the_gateway_tag_that_is_in_receipts(tmp_path, seller_base):
    from rubl402 import receipts

    async with running(tmp_path, seller_base) as (_app, site):
        a, b = site("198.51.100.1"), site("198.51.100.2")
        await a.signup("a@example.com")
        await b.signup("b@example.com")
        page_a = await a.connect(seller_base, name="Лавка А")
        page_b = await b.connect(seller_base, name="Лавка Б")
        label = r"Метка вашего шлюза в квитанциях: <code>([A-Za-z0-9]+)</code>"
        tag_a = re.search(label, page_a).group(1)
        tag_b = re.search(label, page_b).group(1)
        assert tag_a != tag_b
        slug = slug_of(page_a)
        issued = await a.post("/cabinet/keys/new", {"csrf": csrf_of(page_a)})
        key = re.search(r'id="new-key">(r402_[^<]+)<', issued.text).group(1)
        async with a.buyer(slug, key) as session:
            await session.call_tool("r402_topup", {"request": "оплатить вызовы"})
        page = await a.cabinet()
        row = re.search(r'name="payment" value="(\d+)"', page).group(1)
        await a.post("/cabinet/pay", {"csrf": csrf_of(page), "payment": row})
        async with a.buyer(slug, key) as session:
            result = await session.call_tool("company_check", {"inn": "7707083893"})
        assert result.meta[receipts.META_KEY]["body"]["gateway"] == tag_a


def test_gateway_tag_is_escaped_in_the_receipts_block():
    from rubl402.saas import pages

    empty = {"count": 0, "items": [], "anchor": None}
    html = pages._receipts_part(empty, '<img src=x onerror="1">')
    assert "<img" not in html and "&lt;img" in html
    assert "Метка вашего шлюза" in html
    assert "Метка вашего шлюза" not in pages._receipts_part(empty, "")
