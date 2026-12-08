"""Сервис: регистрация, кабинет продавца и шлюзы /s/<slug>/mcp в одном процессе."""

import asyncio
import hmac
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl

from httpcore2 import AsyncNetworkBackend
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from rubl402.app import _HEADERS as _GATEWAY_HEADERS
from rubl402.app import (
    WEB_DIR,
    _public_base,
    _setup_lines,
    panel_payload,
    panel_safe_text,
)
from rubl402.auth import RateLimiter, address_key, hash_key, new_key
from rubl402.config import Settings
from rubl402.demo.probe import (
    MSG_CONNECT,
    MSG_FORBIDDEN,
    MSG_NOT_MCP,
    MSG_TOO_LARGE,
    MSG_URL,
    Examples,
    ProbeError,
    Resolver,
    parse_url,
    probe_catalog,
    system_resolver,
)
from rubl402.money import to_kopecks
from rubl402.onboard import select_tools
from rubl402.prices import PriceList, default_prices, load_prices, save_prices
from rubl402.prodamus import NOTIFY_PATH, check_form_url, check_secret
from rubl402.receipts import KEYS_PATH, ReceiptSigner
from rubl402.saas import pages
from rubl402.saas.crypto import (
    MAX_PASSWORD,
    MIN_PASSWORD,
    TokenBox,
    burn_password_time,
    hash_password,
    verify_password,
)
from rubl402.saas.registry import MAX_ACTIVE, GatewayRegistry, NotConfigured
from rubl402.saas.store import MODES, ControlDB

_log = logging.getLogger(__name__)

# no-referrer заставляет браузер слать с формой «Origin: null», и проверка
# адреса отклоняет собственные формы. same-origin оставляет настоящий Origin,
# а адрес страницы наружу по-прежнему не уходит.
_HEADERS = {**_GATEWAY_HEADERS, "Referrer-Policy": "same-origin"}
COOKIE = "r402_session"
MAX_BODY = 64 * 1024
MAX_TOOLS = 100
MAX_PRICE_KOPECKS = 500_000  # больше max_topup прайса: такой вызов нельзя оплатить
_EMAIL = re.compile(r"[^@\s<>\"'\\]{1,64}@[^@\s<>\"'\\]{1,190}\.[^@\s<>\"'\\.]{2,}")
_SLUG = re.compile(r"[a-z0-9]{12,40}")
_PRICE_ECHO = re.compile(r"[0-9.,]{1,14}")
_LOCAL_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost"]
_LOCAL_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
_FORM_TYPE = "application/x-www-form-urlencoded"
_PROBE_CODES = {
    MSG_URL: "probe_url",
    MSG_FORBIDDEN: "probe_forbidden",
    MSG_CONNECT: "probe_connect",
    MSG_NOT_MCP: "probe_not_mcp",
    MSG_TOO_LARGE: "probe_large",
}


def _match(value: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith(":*"):
            prefix = pattern[:-2]
            rest = value[len(prefix) + 1 :]
            if value == prefix or (
                value.startswith(prefix + ":") and rest.isdigit() and len(rest) <= 5
            ):
                return True
        elif value == pattern:
            return True
    return False


def parse_price(raw: str) -> int | None:
    """Рубли с копейками → целые копейки; ноль, минус и не-число — None."""
    text = raw.strip().replace(",", ".")
    try:
        kopecks = to_kopecks(text)
    except ValueError:
        return None
    return kopecks if 0 < kopecks <= MAX_PRICE_KOPECKS else None


def _text_ok(value: str, limit: int) -> bool:
    return len(value) <= limit and value.isprintable()


class SaasApp:
    """ASGI-приложение: /s/<slug>/mcp — шлюзы, остальное — страницы."""

    def __init__(
        self,
        data_dir: Path,
        secret: str,
        *,
        public_host: str = "",
        bind_host: str = "127.0.0.1",
        bind_port: int = 8000,
        examples: Examples | None = None,
        resolver: Resolver = system_resolver,
        inner_backend: AsyncNetworkBackend | None = None,
        max_active: int = MAX_ACTIVE,
        wall: Callable[[], datetime] | None = None,
        signup_limit: int = 5,
        login_limit: int = 10,
        prodamus_transport=None,
        anchor_urls: str = "",
        anchor_interval: float | None = None,
    ) -> None:
        self._prodamus_transport = prodamus_transport
        self._anchor_urls = anchor_urls
        self._anchor_interval = anchor_interval
        self._box = TokenBox(secret)  # короткий секрет отклоняется здесь
        # ключ квитанций один на сервис; от ключа шифрования токенов он независим:
        # у вывода ключей разные метки
        self._receipt_secret = secret
        self._receipt_keys = ReceiptSigner(secret).public_keys()
        self._dir = Path(data_dir)
        self._public_host = public_host
        self._bind = (bind_host, bind_port)
        self._examples = examples or Examples()
        self._resolver = resolver
        self._inner = inner_backend
        self._max_active = max_active
        self._wall = wall or (lambda: datetime.now(UTC))
        self._local = bind_host in ("127.0.0.1", "localhost", "::1") and not public_host
        self.base = _public_base(
            Settings(public_host=public_host), bind_host, bind_port
        )
        self._hosts = list(_LOCAL_HOSTS)
        self._origins = list(_LOCAL_ORIGINS)
        if public_host:
            self._hosts += [public_host, f"{public_host}:*"]
            self._origins += [self.base, f"{self.base}:*"]
        self._signup = RateLimiter(signup_limit, 60)
        self._login = RateLimiter(login_limit, 60)
        self._probes = RateLimiter(5, 60)
        self._keys = RateLimiter(5, 60)
        self._probe_slots = asyncio.Semaphore(4)
        self.db: ControlDB | None = None
        self.registry: GatewayRegistry | None = None
        self._routes = Starlette(
            routes=[
                Route("/", self._index),
                Route(KEYS_PATH, self._receipt_keys_page),
                Route("/signup", self._signup_page, methods=["GET", "POST"]),
                Route("/login", self._login_page, methods=["GET", "POST"]),
                Route("/logout", self._logout, methods=["POST"]),
                Route("/cabinet", self._cabinet, methods=["GET"]),
                Route("/cabinet/server/check", self._check, methods=["POST"]),
                Route("/cabinet/server/save", self._save, methods=["POST"]),
                Route("/cabinet/payment", self._payment, methods=["POST"]),
                Route("/cabinet/keys/new", self._key_new, methods=["POST"]),
                Route("/cabinet/keys/revoke", self._key_revoke, methods=["POST"]),
                Route("/cabinet/pay", self._pay, methods=["POST"]),
                Mount("/static/fonts", app=StaticFiles(directory=WEB_DIR / "fonts")),
            ]
        )

    # --- жизненный цикл ------------------------------------------------------

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = ControlDB(self._dir / "control.db", self._box)
        self.registry = GatewayRegistry(
            self.db,
            self._dir,
            public_host=self._public_host,
            bind_host=self._bind[0],
            bind_port=self._bind[1],
            examples=self._examples,
            resolver=self._resolver,
            inner_backend=self._inner,
            max_active=self._max_active,
            wall=self._wall,
            prodamus_transport=self._prodamus_transport,
            receipt_secret=self._receipt_secret,
            anchor_urls=self._anchor_urls,
            anchor_interval=self._anchor_interval,
        )
        try:
            yield
        finally:
            await self.registry.close()
            self.db.close()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self._asgi_lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        if scope["path"].startswith("/s/"):
            await self._gateway(scope, receive, send)
            return
        await self._routes(scope, receive, send)

    async def _asgi_lifespan(self, receive, send):
        await receive()
        manager = self.lifespan()
        try:
            await manager.__aenter__()
        except Exception as exc:  # noqa: BLE001 - причину увидит оператор в выводе
            await send({"type": "lifespan.startup.failed", "message": str(exc)})
            return
        print(f"Режим сервиса: {self.base}/", flush=True)
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await manager.__aexit__(None, None, None)
        await send({"type": "lifespan.shutdown.complete"})

    # --- шлюз продавца ---------------------------------------------------------

    async def _gateway(self, scope, receive, send):
        parts = scope["path"].split("/", 3)  # ["", "s", slug, "mcp..."]
        slug = parts[2] if len(parts) > 2 else ""
        rest = "/" + parts[3] if len(parts) > 3 else ""
        gateway = self.db.gateway_by_slug(slug) if _SLUG.fullmatch(slug) else None
        # наружу только протокол MCP и уведомления Продамуса (по подписи):
        # форма ключа и панель отдельного шлюза закрыты
        if gateway is None or rest not in ("/mcp", NOTIFY_PATH):
            await self._plain(404, "не найдено")(scope, receive, send)
            return
        started = False

        async def watch(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            async with self.registry.acquire(gateway.seller_id) as entry:
                inner = {**scope, "path": rest, "raw_path": rest.encode()}
                await entry.app(inner, receive, watch)
        except NotConfigured:
            await self._plain(503, "шлюз продавца ещё не настроен")(
                scope, receive, send
            )
        except Exception:
            if started:
                raise
            # покупателю уходит только фиксированный текст
            _log.exception("шлюз продавца не собрался")
            await self._plain(503, "шлюз временно недоступен")(scope, receive, send)

    @staticmethod
    def _plain(status: int, text: str) -> Response:
        return JSONResponse({"error": text}, status_code=status, headers=_HEADERS)

    # --- общие проверки -------------------------------------------------------

    def _page(self, html: str, status: int = 200) -> Response:
        return HTMLResponse(html, status_code=status, headers=_HEADERS)

    def _redirect(self, location: str) -> Response:
        return RedirectResponse(location, status_code=303, headers=_HEADERS)

    def _host_ok(self, request: Request) -> bool:
        return _match(request.headers.get("host", ""), self._hosts)

    def _origin_ok(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        return origin is None or _match(origin, self._origins)

    def _session(self, request: Request):
        return self.db.session(request.cookies.get(COOKIE), self._wall())

    def _limited(self, request: Request, limiter: RateLimiter) -> Response | None:
        host = request.client.host if request.client else None
        if not limiter.allow(address_key(host)):
            return Response(
                "Слишком много попыток, попробуйте позже.",
                status_code=429,
                headers={**_HEADERS, "Retry-After": "60"},
                media_type="text/plain; charset=utf-8",
            )
        return None

    async def _form(self, request: Request) -> dict[str, str] | Response:
        """Тело формы: тип, размер и число полей ограничены; ошибка — готовый ответ."""
        if request.headers.get("content-type", "").split(";")[0].strip() != _FORM_TYPE:
            return self._plain(415, "нужна форма")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY:
            return self._plain(413, "слишком большой запрос")
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return self._plain(413, "слишком большой запрос")
        try:
            pairs = parse_qsl(
                raw.decode("utf-8"),
                keep_blank_values=True,
                max_num_fields=300,
                strict_parsing=False,
            )
        except (UnicodeDecodeError, ValueError):
            return self._plain(400, "неверный запрос")
        form: dict[str, str] = {}
        for key, value in pairs:
            form.setdefault(key, value)
        return form

    def _guard(self, request: Request) -> Response | None:
        if not (self._host_ok(request) and self._origin_ok(request)):
            return self._plain(403, "чужой адрес")
        return None

    async def _cabinet_post(self, request: Request):
        """Общая проверка действий кабинета: адрес, сессия, форма, CSRF-токен."""
        denied = self._guard(request)
        if denied is not None:
            return denied
        session = self._session(request)
        if session is None:
            return self._redirect("/login")
        form = await self._form(request)
        if isinstance(form, Response):
            return form
        if not hmac.compare_digest(
            form.get("csrf", "").encode(), session.csrf.encode()
        ):
            return self._plain(403, "запрос отклонён")
        return session, form

    def _start_session(self, seller_id: int, response: Response) -> Response:
        token, _ = self.db.create_session(seller_id, self._wall())
        response.set_cookie(
            COOKIE,
            token,
            max_age=7 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=not self._local,
            path="/",
        )
        return response

    # --- страницы входа ---------------------------------------------------------

    async def _index(self, request: Request) -> Response:
        if not self._host_ok(request):
            return self._plain(403, "чужой адрес")
        return self._page(pages.index())

    async def _receipt_keys_page(self, request: Request) -> Response:
        return JSONResponse(self._receipt_keys, headers=_GATEWAY_HEADERS)

    async def _signup_page(self, request: Request) -> Response:
        return await self._auth(request, "signup")

    async def _login_page(self, request: Request) -> Response:
        return await self._auth(request, "login")

    async def _auth(self, request: Request, kind: str) -> Response:
        if not self._host_ok(request):
            return self._plain(403, "чужой адрес")
        if request.method == "GET":
            if self._session(request) is not None:
                return self._redirect("/cabinet")
            return self._page(pages.auth_form(kind))
        denied = self._guard(request)
        if denied is not None:
            return denied
        if (
            limited := self._limited(
                request, self._signup if kind == "signup" else self._login
            )
        ) is not None:
            return limited
        form = await self._form(request)
        if isinstance(form, Response):
            return form
        email = form.get("email", "").strip().lower()
        password = form.get("password", "")
        if kind == "signup":
            return await self._do_signup(email, password)
        return await self._do_login(email, password)

    async def _do_signup(self, email: str, password: str) -> Response:
        valid = (
            len(email) <= 254
            and _EMAIL.fullmatch(email)
            and MIN_PASSWORD <= len(password) <= MAX_PASSWORD
        )
        if not valid:
            return self._page(pages.auth_form("signup", "signup"), 400)
        hashed = await asyncio.to_thread(hash_password, password)
        seller_id = self.db.create_seller(email, hashed, self._wall())
        if seller_id is None:
            return self._page(pages.auth_form("signup", "signup"), 400)
        return self._start_session(seller_id, self._redirect("/cabinet"))

    async def _do_login(self, email: str, password: str) -> Response:
        found = self.db.seller_by_email(email) if len(email) <= 254 else None
        if len(password) > MAX_PASSWORD:
            found = None
        if found is None:
            # то же время работы и тот же ответ, что при неверном пароле
            await asyncio.to_thread(burn_password_time, password[:MAX_PASSWORD])
            ok = False
        else:
            ok = await asyncio.to_thread(verify_password, password, found[1])
        if not ok:
            return self._page(pages.auth_form("login", "credentials"), 401)
        return self._start_session(found[0], self._redirect("/cabinet"))

    async def _logout(self, request: Request) -> Response:
        checked = await self._cabinet_post(request)
        if isinstance(checked, Response):
            return checked
        self.db.end_session(request.cookies.get(COOKIE))
        response = self._redirect("/")
        response.delete_cookie(COOKIE, path="/")
        return response

    # --- кабинет ------------------------------------------------------------------

    async def _view(
        self,
        session,
        *,
        error: str | None = None,
        notice: str | None = None,
        prices: list[tuple[str, str]] | None = None,
        price_url: str = "",
        form_url: str = "",
        form_name: str | None = None,
        new_key_value: str = "",
    ) -> dict:
        db, registry = self.db, self.registry
        gw = db.gateway(session.seller_id)
        _, prices_path = registry.paths(session.seller_id)
        if prices is None and prices_path.is_file():
            try:
                saved = load_prices(str(prices_path)).tools
            except ValueError:
                saved = {}
            prices = [(n, pages.price_value(k)) for n, k in saved.items() if k > 0]
            price_url = gw.upstream_url
        view = {
            "csrf": session.csrf,
            "email": db.seller_email(session.seller_id),
            "gateway": gw,
            "has_upstream_token": bool(gw.upstream_token_enc),
            "form_url": form_url or gw.upstream_url,
            "form_name": gw.seller_name if form_name is None else form_name,
            "prices": prices or [],
            "price_url": price_url or gw.upstream_url,
            "error": error,
            "notice": notice,
            "ready": False,
            "test_mode": gw.mode == "test",
            "prodamus_notify_url": self.registry.notify_url(gw.slug),
        }
        configured = bool(gw.upstream_url) and prices_path.is_file()
        if not configured:
            return view
        try:
            async with registry.acquire(session.seller_id) as entry:
                ledger = entry.ledger
                safe = panel_safe_text(entry.settings)
                # Перепроверка подписей двадцати квитанций — до 0,8 с процессора.
                # Журнал открыт с check_same_thread=False и закрыт своим замком,
                # поэтому читать его из потока безопасно; цикл событий остаётся
                # свободным для остальных продавцов. Метка шлюза читается тут же.
                payload, tag = await asyncio.to_thread(
                    self._receipts_view, ledger, safe
                )
                pending = []
                keys = []
                for account in ledger.accounts()[:200]:
                    revoked = ledger.account_revoked(account["id"])
                    keys.append({**account, "revoked": revoked})
                    row = ledger.pending_payment(account["id"])
                    if row is not None and (
                        row.kind == "invoice" or gw.mode == "prodamus"
                    ):
                        pending.append(row)
                # Оплаченный в заглушке счёт зачисляется при следующем вызове
                # покупателя; до него кнопка оплаты вела бы в отказ.
                invoices = registry.fake(session.seller_id).invoices
                settled = {
                    p.row_id
                    for p in pending
                    if gw.mode == "test"
                    and p.payment_id in invoices
                    and invoices[p.payment_id].status != "pending"
                }
                base = f"{self.base}/s/{gw.slug}"
                view.update(
                    ready=True,
                    gateway_url=f"{base}/mcp",
                    snippets=_setup_lines(base, new_key_value or "<ключ покупателя>"),
                    new_key=new_key_value,
                    keys=keys,
                    pending=[
                        {
                            "row_id": p.row_id,
                            "account_id": p.account_id,
                            "amount": p.amount,
                            "paid": p.row_id in settled,
                        }
                        for p in pending
                    ],
                    events=payload["events"][:10],
                    receipts=payload["receipts"],
                    gateway_tag=tag,
                    revenue_today=payload["revenue_today"],
                    revenue_total=ledger.revenue(datetime(2000, 1, 1, tzinfo=UTC)),
                )
        except NotConfigured:
            view["error"] = view["error"] or "no_gateway"
        except Exception:  # noqa: BLE001 - кабинет открывается и при неисправном шлюзе
            _log.exception("шлюз продавца не собрался")
            view["error"] = view["error"] or "no_gateway"
        return view

    def _receipts_view(self, ledger, safe):
        """Тяжёлая часть кабинета; вызывается только из потока, не из цикла."""
        payload = panel_payload(ledger, self._wall, safe, self._receipt_keys)
        return payload, ledger.gateway_tag()

    async def _render(self, session, status: int = 200, **kwargs) -> Response:
        return self._page(pages.cabinet(await self._view(session, **kwargs)), status)

    async def _cabinet(self, request: Request) -> Response:
        if not self._host_ok(request):
            return self._plain(403, "чужой адрес")
        session = self._session(request)
        if session is None:
            return self._redirect("/login")
        notice = request.query_params.get("ok")
        return await self._render(
            session, notice=notice if notice in pages.NOTICES else None
        )

    async def _probe(self, seller_id: int, url: str, token: str):
        """(цель, инструменты) или код ошибки для страницы; тексты — фиксированные."""
        if not self._probes.allow(seller_id):
            return "again"
        if self._probe_slots.locked():
            return "busy"
        async with self._probe_slots:
            try:
                target, tools = await probe_catalog(
                    url,
                    resolver=self._resolver,
                    examples=self._examples,
                    inner_backend=self._inner,
                    token=token or None,
                )
            except ProbeError as exc:
                return _PROBE_CODES.get(exc.message, "probe_connect")
        valid, _ = select_tools(tools)
        if not valid or len(valid) > MAX_TOOLS:
            return "tools"
        return target, valid

    def _token_for(self, gw, url: str, typed: str) -> tuple[str, str | None]:
        """(токен для проверки, что записать). Сохранённый токен уходит только на
        тот адрес, для которого он сохранён."""
        if typed:
            return typed, typed
        try:
            same = str(parse_url(url)) == gw.upstream_url
        except ProbeError:
            same = False
        return (self.db.upstream_token(gw), None) if same else ("", "")

    async def _check(self, request: Request) -> Response:
        checked = await self._cabinet_post(request)
        if isinstance(checked, Response):
            return checked
        session, form = checked
        url, name = form.get("url", ""), form.get("name", "").strip()
        if not _text_ok(name, 60):
            return await self._render(session, 400, error="name", form_url=url)
        gw = self.db.gateway(session.seller_id)
        token, _ = self._token_for(gw, url, form.get("token", ""))
        result = await self._probe(session.seller_id, url, token)
        if isinstance(result, str):
            return await self._render(
                session, 422, error=result, form_url=url, form_name=name
            )
        target, tools = result
        proposal = default_prices([t.name for t in tools]).tools
        return await self._render(
            session,
            prices=[(n, pages.price_value(k)) for n, k in proposal.items()],
            price_url=target.url,
            form_url=url,
            form_name=name,
        )

    async def _save(self, request: Request) -> Response:
        checked = await self._cabinet_post(request)
        if isinstance(checked, Response):
            return checked
        session, form = checked
        url, name = form.get("url", ""), form.get("name", "").strip()
        if not _text_ok(name, 60):
            return await self._render(session, 400, error="name", form_url=url)
        gw = self.db.gateway(session.seller_id)
        token, to_store = self._token_for(gw, url, form.get("token", ""))
        result = await self._probe(session.seller_id, url, token)
        if isinstance(result, str):
            return await self._render(
                session, 422, error=result, form_url=url, form_name=name
            )
        target, tools = result
        # имена берутся из свежего каталога сервера, а не из формы
        prices: dict[str, int] = {}
        echo: list[tuple[str, str]] = []
        failed = False
        for tool in tools:
            raw = form.get("p:" + tool.name, "")
            kopecks = parse_price(raw)
            echo.append((tool.name, raw if _PRICE_ECHO.fullmatch(raw) else ""))
            if kopecks is None:
                failed = True
            else:
                prices[tool.name] = kopecks
        if failed:
            return await self._render(
                session,
                400,
                error="price",
                prices=echo,
                price_url=target.url,
                form_url=url,
                form_name=name,
            )
        _, prices_path = self.registry.paths(session.seller_id)
        prices_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        base = default_prices([])
        save_prices(str(prices_path), PriceList(tools=prices, packages=base.packages))
        self.db.save_server(session.seller_id, target.url, to_store, name, self._wall())
        await self.registry.invalidate(session.seller_id)
        return self._redirect("/cabinet?ok=server")

    async def _payment(self, request: Request) -> Response:
        checked = await self._cabinet_post(request)
        if isinstance(checked, Response):
            return checked
        session, form = checked
        mode, typed = form.get("mode", ""), form.get("ytoken", "")
        gw = self.db.gateway(session.seller_id)
        if mode not in MODES:
            return await self._render(session, 400, error="mode")
        pform: str | None = None
        psecret = form.get("psecret", "")
        if mode == "prodamus":
            try:
                pform = check_form_url(form.get("pform", "") or gw.prodamus_form_url)
            except ValueError:
                return await self._render(session, 400, error="prodamus_url")
            if psecret:
                try:
                    check_secret(psecret)
                except ValueError:
                    return await self._render(session, 400, error="prodamus_key")
            elif not gw.prodamus_secret_enc:
                return await self._render(session, 400, error="need_secret")
        if typed and not (
            8 <= len(typed) <= 512
            and typed.isprintable()
            and not any(c.isspace() for c in typed)
        ):
            return await self._render(session, 400, error="token")
        if mode == "yookassa" and not typed and not gw.yookassa_token_enc:
            return await self._render(session, 400, error="need_token")
        self.db.save_payment(
            session.seller_id,
            mode,
            typed or None,
            self._wall(),
            prodamus_form_url=pform,
            prodamus_secret=psecret or None,
        )
        await self.registry.invalidate(session.seller_id)
        return self._redirect("/cabinet?ok=payment")

    async def _key_new(self, request: Request) -> Response:
        checked = await self._cabinet_post(request)
        if isinstance(checked, Response):
            return checked
        session, _ = checked
        if not self._keys.allow(session.seller_id):
            return await self._render(session, 429, error="again")
        key = new_key()
        try:
            async with self.registry.acquire(session.seller_id) as entry:
                entry.ledger.create_account(hash_key(key))  # в базе только хеш
        except Exception:  # noqa: BLE001 - причина не показывается
            self._keys.refund(session.seller_id)
            return await self._render(session, 409, error="not_configured")
        return await self._render(session, new_key_value=key)

    async def _key_revoke(self, request: Request) -> Response:
        checked = await self._cabinet_post(request)
        if isinstance(checked, Response):
            return checked
        session, form = checked
        raw = form.get("account", "")
        found = False
        if raw.isascii() and raw.isdecimal() and len(raw) <= 18:
            try:
                async with self.registry.acquire(session.seller_id) as entry:
                    found = entry.ledger.revoke_account(int(raw))
            except Exception:  # noqa: BLE001
                found = False
        if not found:
            return await self._render(session, 404, error="no_such_key")
        return self._redirect("/cabinet?ok=revoked")

    async def _pay(self, request: Request) -> Response:
        """Тестовая оплата: человек «платит» в заглушке ЮKassa."""
        checked = await self._cabinet_post(request)
        if isinstance(checked, Response):
            return checked
        session, form = checked
        raw = form.get("payment", "")
        gw = self.db.gateway(session.seller_id)
        paid = False
        if gw.mode == "test" and raw.isascii() and raw.isdecimal() and len(raw) <= 18:
            try:
                async with self.registry.acquire(session.seller_id) as entry:
                    row = entry.ledger.payment_by_row(int(raw))
                    fake = self.registry.fake(session.seller_id)
                    invoice = fake.invoices.get(row.payment_id) if row else None
                    if (
                        row is not None
                        and row.status == "pending"
                        and row.kind == "invoice"
                        and invoice is not None
                        and invoice.status == "pending"
                    ):
                        fake.pay_invoice(row.payment_id)
                        paid = True
            except Exception:  # noqa: BLE001
                paid = False
        if not paid:
            return await self._render(session, 404, error="no_such_invoice")
        return self._redirect("/cabinet?ok=paid")
