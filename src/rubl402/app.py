"""Сборка сервиса: MCP для покупателей, страница ключа, фоновые задачи.

build_app в сеть не ходит: внешние службы подменяются именованными параметрами.
"""

import asyncio
import base64
import binascii
import hmac
import html
import logging
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mcp import MCPError, types
from mcp.server import Server, ServerRequestContext
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from rubl402 import prodamus
from rubl402.anchor import Stamper, anchor_once, parse_urls, upgrade_pending
from rubl402.auditor import Auditor
from rubl402.auth import RateLimiter, address_key, hash_key, new_key, resolve
from rubl402.cashier import Cashier
from rubl402.config import Settings
from rubl402.gateway import UPSTREAM_TIMEOUT_S, Gateway
from rubl402.ledger import Ledger
from rubl402.llm import OpenAICompatLLM
from rubl402.notify import (
    LogNotifier,
    TelegramNotifier,
    deliver_outbox,
    quiet_http_logs,
)
from rubl402.prices import load_prices
from rubl402.receipts import KEYS_PATH, ReceiptSigner, body_hash, verify_cached
from rubl402.saas.transport import checked_transport
from rubl402.textsafe import strip_links
from rubl402.upstream import CallOutcome, McpUpstream, ToolDef
from rubl402.yookassa import McpYooKassa, ReceiptRule

_log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
TOOLS_CACHE_S = 30.0
LIST_TIMEOUT_S = 15.0
RETRY_REVERSAL_EVERY_S = 5.0
CALLS_PER_MINUTE_PER_ACCOUNT = 120
KEYS_PER_MINUTE = 5
KEYS_PER_DAY = 20
TOO_OFTEN = "слишком часто"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")

_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
}

_PANEL_REDACT = re.compile(
    r"(?:in-)?[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}|"
    r"\b[a-f\d]{64}\b|r402_[\w-]+|Bearer\s+\S+",
    re.IGNORECASE,
)
_PANEL_ARG_FIELDS = frozenset(
    {
        "id",
        "limit",
        "amount",
        "cart",
        "expires_at",
        "description",
        "status",
        "created_at_gte",
        "created_at_lte",
        "next_cursor",
        "payment_method",
    }
)


def panel_safe_text(settings):
    """Очистка текста для панели: секреты, идентификаторы, ссылки. Общая для /demo."""
    secrets = [
        v
        for v in (
            settings.yookassa_mcp_token,
            settings.llm_api_key,
            settings.telegram_token,
            settings.panel_password,
            settings.upstream_token,
            settings.prodamus_secret_key,
            settings.receipt_secret_key,
            *settings.llm_extra_headers.values(),
        )
        if v
    ]

    def safe_text(value):
        for secret in secrets:
            value = value.replace(secret, "…")
        return strip_links(_PANEL_REDACT.sub("…", value))[:500]

    return safe_text


RECEIPTS_SHOWN = 20


def receipts_payload(ledger, receipt_keys):
    """Квитанции для экранов. None — квитанции выключены, показывать нечего.

    `ok` — исход проверки всех подписей прямо сейчас, а не признак из базы:
    запись, изменённая в обход шлюза, краснеет при следующем обновлении.
    """
    if receipt_keys is None:
        return None
    items = []
    for receipt in ledger.recent_receipts(RECEIPTS_SHOWN):
        body = receipt.get("body", {})
        items.append(
            {
                "seq": body.get("seq"),
                "tool": str(body.get("tool", ""))[:100],
                "amount_kopecks": body.get("amount_kopecks"),
                "issued_at": body.get("issued_at"),
                "hash": body_hash(body)[:16],
                "ok": verify_cached(receipt, receipt_keys),
            }
        )
    head = ledger.receipt_head()
    last = ledger.last_anchor()
    anchor = None
    if last is not None:
        anchor = {
            "seq": last["seq"],
            "calendar": last["calendar"],
            "created_at": last["created_at"].isoformat(),
        }
    return {
        "count": head[0] if head else 0,
        "algorithms": sorted(receipt_keys["keys"]),
        "items": items,
        "anchor": anchor,
    }


def panel_payload(ledger, wall, safe_text, receipt_keys=None):
    """Данные панели владельца; тот же состав отдаёт /panel/data.json и /demo."""
    midnight = wall().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    events = [
        {
            **row,
            "kind": safe_text(row["kind"]),
            "text": safe_text(row["text"]),
            "created_at": row["created_at"].isoformat(),
        }
        for row in ledger.events(50)
    ]
    calls = []
    for row in ledger.mcp_calls(50):
        # В args бывают идентификаторы, корзина и ключ курсора. Показываем
        # только безопасные имена полей, без значений и свободного текста.
        calls.append(
            {
                "actor": safe_text(row["actor"]),
                "tool": safe_text(row["tool"]),
                "args": sorted(_PANEL_ARG_FIELDS.intersection(row["args"])),
                "ok": row["ok"],
                "created_at": row["created_at"].isoformat(),
            }
        )
    return {
        "revenue_today": ledger.revenue(midnight),
        "accounts": ledger.accounts(),
        "events": events,
        "mcp_calls": calls,
        "receipts": receipts_payload(ledger, receipt_keys),
    }


def _panel_routes(settings, ledger, wall, clock, receipt_keys=None):
    failures = RateLimiter(10, 60, clock)
    expected = settings.panel_password.encode()
    safe_text = panel_safe_text(settings)

    def access(request):
        if not expected:
            return Response(status_code=404, headers=_HEADERS)
        header = request.headers.get("authorization")
        if header is not None:
            ip = address_key(_client_host(request))
            if failures.full(ip):
                return Response(
                    status_code=429, headers={**_HEADERS, "Retry-After": "60"}
                )
            scheme, _, encoded = header.partition(" ")
            if scheme.lower() == "basic":
                try:
                    _, colon, password = base64.b64decode(
                        encoded, validate=True
                    ).partition(b":")
                except (ValueError, binascii.Error):
                    colon, password = b"", b""
                if colon and hmac.compare_digest(password, expected):
                    return None
            failures.allow(ip)
        return Response(
            status_code=401,
            headers={
                **_HEADERS,
                "WWW-Authenticate": 'Basic realm="rubl402", charset="UTF-8"',
            },
        )

    async def page(request):
        return access(request) or FileResponse(WEB_DIR / "panel.html", headers=_HEADERS)

    async def script(request):
        return FileResponse(
            WEB_DIR / "panel.js", media_type="text/javascript", headers=_HEADERS
        )

    async def data(request):
        denied = access(request)
        if denied is not None:
            return denied
        return JSONResponse(
            panel_payload(ledger, wall, safe_text, receipt_keys), headers=_HEADERS
        )

    return [
        Route("/panel", page),
        Route("/panel/data.json", data),
        Route("/static/panel.js", script),
    ]


def _public_base(settings: Settings, host: str, port: int) -> str:
    local = "[::1]" if host == "::1" else host
    host = settings.public_host or f"{local}:{port}"
    name = re.sub(r":[0-9]+$", "", host)
    return f"{'http' if name in LOCAL_HOSTS else 'https'}://{host}"


def render(template: str, values: dict[str, str]) -> str:
    """Подстановка за один проход с экранированием: значение не разбирается заново."""
    return re.sub(
        r"\{\{(\w+)\}\}",
        lambda m: html.escape(values.get(m.group(1), ""), quote=True),
        template,
    )


def _setup_lines(base: str, key: str) -> dict[str, str]:
    url = f"{base}/mcp"
    return {
        "claude_code": (
            f"claude mcp add --transport http rubl402 {url} "
            f'--header "Authorization: Bearer {key}"'
        ),
        "codex": (
            "[mcp_servers.rubl402]\n"
            f'url = "{url}"\n'
            f'http_headers = {{ Authorization = "Bearer {key}" }}'
        ),
        "opencode": (
            '{ "mcp": { "rubl402": { "type": "remote", '
            f'"url": "{url}", '
            f'"headers": {{ "Authorization": "Bearer {key}" }} }} }} }}'
        ),
    }


def _client_host(request: Request) -> str | None:
    return request.client.host if request.client else None


class _BearerGuard:
    """Чистая ASGI-middleware: ключ проверяется в каждом запросе к /mcp.

    Сессий нет: украденный идентификатор сессии без ключа бесполезен, а чужой
    ключ не продолжает чужую сессию. Счёт кладётся в scope["state"].
    """

    def __init__(self, app, ledger: Ledger) -> None:
        self._app = app
        self._ledger = ledger

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            headers = dict(scope["headers"])
            account_id = resolve(
                self._ledger, headers.get(b"authorization", b"").decode("latin-1")
            )
            if account_id is None:
                await self._reply(
                    scope, receive, send, 401, {"WWW-Authenticate": "Bearer"}
                )
                return
            if scope["method"] in ("GET", "DELETE"):
                # без сессий GET держал бы бесконечный поток SSE
                await self._reply(scope, receive, send, 405, {"Allow": "POST"})
                return
            scope.setdefault("state", {})["account_id"] = account_id
        await self._app(scope, receive, send)

    @staticmethod
    async def _reply(scope, receive, send, status: int, headers: dict) -> None:
        body = {401: "нужен ключ покупателя", 405: "метод не поддерживается"}[status]
        response = JSONResponse({"error": body}, status_code=status, headers=headers)
        await response(scope, receive, send)


class _CallLimits:
    """120 вызовов в минуту на счёт и на адрес (для счетов без зачислений)."""

    def __init__(self, settings: Settings, clock: Callable[[], float]) -> None:
        self._account = RateLimiter(CALLS_PER_MINUTE_PER_ACCOUNT, 60, clock)
        self._address = RateLimiter(settings.calls_per_minute_per_address, 60, clock)

    def allow(self, ledger: Ledger, account_id: int, source: str | None) -> bool:
        if not self._account.allow(("account", account_id)):
            return False
        over_address = not ledger.has_credit(account_id) and not self._address.allow(
            ("address", address_key(source))
        )
        if over_address:
            self._account.refund(("account", account_id))
            return False
        return True


class _ToolsCache:
    """Список инструментов на 30 секунд; обновление — одна общая задача."""

    def __init__(self, gateway: Gateway, clock: Callable[[], float]) -> None:
        self._gateway = gateway
        self._clock = clock
        self._tools: list[ToolDef] | None = None
        self._at: float | None = None
        self._refresh: asyncio.Task | None = None

    async def get(self) -> list[ToolDef]:
        now = self._clock()
        fresh = self._at is not None and now - self._at < TOOLS_CACHE_S
        if self._tools is not None and fresh:
            return self._tools
        if self._refresh is None or self._refresh.done():
            self._refresh = asyncio.create_task(self._load())
        # shield: отмена одного ждущего не обрывает обновление для остальных
        return await asyncio.shield(self._refresh)

    async def _load(self) -> list[ToolDef]:
        try:
            async with asyncio.timeout(LIST_TIMEOUT_S):
                self._tools = await self._gateway.list_tools()
        except Exception:  # noqa: BLE001 - продавец недоступен: прошлый список или свои
            if self._tools is None:
                self._tools = self._gateway.own_tools()
        finally:
            self._at = self._clock()  # неудачный запрос тоже обновляет время кеша
        return self._tools


def _to_result(out: CallOutcome) -> types.CallToolResult:
    content: list[dict] = []
    if out.text or not out.parts:
        content.append({"type": "text", "text": out.text})
    content.extend(out.parts)
    data: dict = {"content": content, "isError": out.is_error}
    if out.structured is not None:
        data["structuredContent"] = out.structured
    if out.meta:
        data["_meta"] = out.meta
    return types.CallToolResult.model_validate(data)


def _caller(ctx: ServerRequestContext) -> tuple[int, str | None]:
    request = ctx.request
    account_id = (
        None if request is None else request.scope.get("state", {}).get("account_id")
    )
    if account_id is None:
        raise MCPError(-32001, "нет доступа")
    return account_id, _client_host(request)


async def _retry_loop(gateway: Gateway) -> None:
    while True:
        await asyncio.sleep(RETRY_REVERSAL_EVERY_S)
        try:
            gateway.retry_reversals()
        except Exception:  # noqa: BLE001 - фоновая задача не должна умирать
            _log.warning("повтор отмены списаний упал")


def build_app(
    settings: Settings,
    *,
    yookassa=None,
    upstream=None,
    llm=None,
    notifier=None,
    now: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] | None = None,
    probe_yookassa: bool = False,
    bind_host: str = "127.0.0.1",
    bind_port: int = 8000,
    notify_url: str | None = None,
    prodamus_transport=None,
    anchor_transport=None,
    livemode: bool = False,
) -> Starlette:
    quiet_http_logs()
    clock = monotonic or time.monotonic
    wall = now or (lambda: datetime.now(UTC))
    ledger = Ledger(settings.db_path)
    try:
        prices = load_prices(settings.prices_path)
        if upstream is None:
            if not settings.upstream_url:
                raise ValueError("UPSTREAM_URL не задан")
            upstream = McpUpstream(
                settings.upstream_url,
                settings.upstream_token or None,
                timeout=UPSTREAM_TIMEOUT_S,
            )
        audit_yk = yookassa
        owned_transport = None
        extra_routes: list = []
        receipt_rule = None
        if settings.payment_provider == "prodamus":
            built, owned_transport = _prodamus_client(
                settings,
                _public_base(settings, bind_host, bind_port),
                notify_url,
                prodamus_transport,
            )
            yookassa = audit_yk = yookassa or built
            extra_routes.append(
                prodamus.notify_route(settings.prodamus_secret_key, ledger, clock)
            )
        elif yookassa is None:
            if settings.yookassa_receipt_vat_code:
                receipt_rule = ReceiptRule(
                    settings.yookassa_receipt_vat_code,
                    settings.yookassa_receipt_subject,
                    settings.yookassa_receipt_tax_system_code or None,
                )
            yookassa = McpYooKassa(
                settings.yookassa_mcp_url,
                settings.yookassa_mcp_token,
                ledger,
                "gateway",
                receipt=receipt_rule,
            )
            audit_yk = McpYooKassa(
                settings.yookassa_mcp_url,
                settings.yookassa_mcp_token,
                ledger,
                "auditor",
            )
        owned_bot = None
        if notifier is None:
            token = settings.telegram_token.strip()
            if token and any(c.isspace() for c in token):
                ledger.add_event(
                    "telegram_misconfigured",
                    "В токене бота пробел: уведомления пишутся в Журнал",
                )
            elif token:
                owned_bot = TelegramNotifier(
                    token, settings.telegram_chat_id, ledger, clock=clock
                )
            notifier = owned_bot or LogNotifier(ledger)
        owned_llm = None
        if llm is None and settings.llm_base_url and settings.llm_model:
            owned_llm = OpenAICompatLLM(
                settings.llm_base_url,
                settings.llm_api_key,
                settings.llm_model,
                settings.llm_extra_headers,
                extra_body=settings.llm_extra_body,
            )
            llm = owned_llm
        cashier = Cashier(
            llm,
            yookassa,
            ledger,
            prices,
            settings.seller_name,
            clock=clock,
            topup_mode=settings.topup_mode,
            invoices_enabled=settings.invoices_enabled,
        )
        signer = receipt_keys = stamper = None
        if settings.receipt_anchor_urls:
            if not settings.receipt_secret_key:
                raise ValueError(
                    "RECEIPT_ANCHOR_URLS задан без RECEIPT_SECRET_KEY: заверять нечего"
                )
            stamper = Stamper(
                parse_urls("RECEIPT_ANCHOR_URLS", settings.receipt_anchor_urls),
                anchor_transport,
            )
        if settings.receipt_secret_key:
            signer = ReceiptSigner(settings.receipt_secret_key)
            receipt_keys = signer.public_keys()

            async def receipt_keys_page(request: Request) -> Response:
                return JSONResponse(receipt_keys, headers=_HEADERS)

            extra_routes.append(Route(KEYS_PATH, receipt_keys_page))
        gateway = Gateway(
            ledger,
            prices,
            upstream,
            cashier,
            free_per_address=settings.max_concurrent_free_per_address,
            receipts=signer,
            livemode=livemode,
            payer_email=receipt_rule is not None,
        )
        auditor = Auditor(
            llm, audit_yk, ledger, prices, notifier, clock=clock, now=wall
        )
    except BaseException:
        ledger.close()
        raise
    limits = _CallLimits(settings, clock)
    tools_cache = _ToolsCache(gateway, clock)
    keys_minute = RateLimiter(KEYS_PER_MINUTE, 60, clock)
    keys_day = RateLimiter(KEYS_PER_DAY, 86400, clock)
    base = _public_base(settings, bind_host, bind_port)
    template = (WEB_DIR / "key.html").read_text(encoding="utf-8")
    seller = settings.seller_name or "платный MCP-сервер"

    async def on_list_tools(ctx: ServerRequestContext, params) -> types.ListToolsResult:
        account_id, source = _caller(ctx)
        if not limits.allow(ledger, account_id, source):
            raise MCPError(-32000, TOO_OFTEN)
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=t.name, description=t.description, input_schema=t.input_schema
                )
                for t in await tools_cache.get()
            ]
        )

    async def on_call_tool(
        ctx: ServerRequestContext, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        account_id, source = _caller(ctx)
        if not limits.allow(ledger, account_id, source):
            return _to_result(
                CallOutcome(
                    f"{TOO_OFTEN}, повторите вызов {params.name} через минуту", True
                )
            )
        out = await gateway.call(
            account_id, params.name, params.arguments or {}, source=source
        )
        return _to_result(out)

    async def index(request: Request) -> Response:
        values = {"seller": seller, "form_hidden": "", "result_hidden": "hidden"}
        return HTMLResponse(render(template, values), headers=_HEADERS)

    async def create_key(request: Request) -> Response:
        address = address_key(_client_host(request))
        if not keys_minute.allow(address):
            return _too_many()
        if not keys_day.allow(address):
            keys_minute.refund(address)
            return _too_many()
        key = new_key()
        ledger.create_account(hash_key(key))  # в базе только хеш
        effective_base = base
        if bind_port == 0 and not settings.public_host and request.scope.get("server"):
            effective_base = _public_base(
                settings, bind_host, request.scope["server"][1]
            )
        values = {
            "seller": seller,
            "form_hidden": "hidden",
            "result_hidden": "",
            "key": key,
            **_setup_lines(effective_base, key),
        }
        return HTMLResponse(render(template, values), headers=_HEADERS)

    def _too_many() -> Response:
        return Response(
            "Слишком много запросов ключа, попробуйте позже.",
            status_code=429,
            headers={**_HEADERS, "Retry-After": "60"},
            media_type="text/plain; charset=utf-8",
        )

    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    if settings.public_host:
        hosts += [settings.public_host, f"{settings.public_host}:*"]
        origins += [f"{base}", f"{base}:*"]
    server = Server("rubl402", on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    app = server.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=origins,
        ),
        custom_starlette_routes=[
            Route("/", index),
            Route("/keys", create_key, methods=["POST"]),
            *_panel_routes(settings, ledger, wall, clock, receipt_keys),
            *extra_routes,
            Mount("/static/fonts", app=StaticFiles(directory=WEB_DIR / "fonts")),
        ],
    )
    app.add_middleware(_BearerGuard, ledger=ledger)

    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with inner(application) as state:
            tasks: list[asyncio.Task] = []
            try:
                await _on_start(
                    settings,
                    ledger,
                    gateway,
                    yookassa,
                    wall,
                    probe_yookassa,
                    receipts_on=signer is not None,
                )
                tasks.append(asyncio.create_task(_retry_loop(gateway)))
                tasks.append(asyncio.create_task(_outbox_loop(ledger, notifier)))
                if owned_bot is not None:
                    tasks.append(asyncio.create_task(owned_bot.poll_forever()))
                tasks.append(
                    asyncio.create_task(
                        _audit_loop(auditor, settings.audit_interval_seconds)
                    )
                )
                if stamper is not None:
                    tasks.append(
                        asyncio.create_task(
                            _anchor_loop(
                                ledger,
                                stamper,
                                wall,
                                settings.receipt_anchor_interval_seconds,
                            )
                        )
                    )
                yield state
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                # сначала дождаться начатого, потом закрывать базу
                await cashier.drain()
                await gateway.drain()
                if owned_transport is not None:
                    await owned_transport.close_for_real()
                if owned_llm is not None:
                    await owned_llm.aclose()
                if owned_bot is not None:
                    await owned_bot.aclose()
                ledger.close()

    app.router.lifespan_context = lifespan
    app.state.ledger = ledger
    app.state.gateway = gateway
    app.state.cashier = cashier
    app.state.auditor = auditor
    app.state.notifier = notifier
    app.state.receipt_keys = receipt_keys
    return app


def _prodamus_client(settings, base, notify_url, transport):
    """Клиент страницы Продамуса и транспорт, который закроет шлюз."""
    form_url = prodamus.check_form_url(settings.prodamus_form_url)
    prodamus.check_secret(settings.prodamus_secret_key)
    if settings.topup_mode != "payment" or settings.invoices_enabled:
        raise ValueError("Продамус работает только в режиме payment, без счетов")
    if notify_url is None:
        if not settings.public_host:
            raise ValueError(
                "PAYMENT_PROVIDER=prodamus требует PUBLIC_HOST: Продамусу нужен "
                "адрес, на который слать уведомления об оплате"
            )
        notify_url = f"{base}{prodamus.NOTIFY_PATH}"
    owned = None
    if transport is None:
        transport = owned = checked_transport(form_url)
    name = "Пополнение баланса"
    if settings.seller_name:
        name = f"{name}, {settings.seller_name}"
    client = prodamus.ProdamusPayments(
        form_url,
        settings.prodamus_secret_key,
        notify_url,
        transport=transport,
        product_name=name,
        demo_mode=settings.prodamus_demo_mode,
    )
    return client, owned


async def _outbox_loop(ledger, notifier):
    while True:
        await asyncio.sleep(30)
        try:
            await deliver_outbox(ledger, notifier)
        except Exception:  # noqa: BLE001 - журнал мог быть временно занят
            _log.warning("Очередь уведомлений будет проверена повторно")


ANCHOR_CHECK_EVERY_S = 600.0
# После неудачи календарь не опрашивается чаще раза в минуту, какой бы интервал
# ни стоял в настройках: иначе недоступный календарь получал бы сотни запросов
# в секунду.
ANCHOR_RETRY_MIN_S = 60.0
# Нижняя граница паузы и после удачного круга: ноль или отрицательный интервал
# не должен превращать цикл в непрерывное чтение базы.
ANCHOR_IDLE_MIN_S = 1.0


async def anchor_tick(ledger, stamper, wall, interval) -> bool:
    """Один такт заверения. Сбой календаря — событие, а не остановка шлюза.

    False — заверить не удалось. Запись события сама может упереться в занятую
    базу; это не должно ни скрыть исход такта, ни уронить цикл.
    """
    try:
        seq = await anchor_once(ledger, stamper, wall(), timedelta(seconds=interval))
    except Exception as exc:  # noqa: BLE001 - отмена (BaseException) не глотается
        try:
            last = ledger.last_event_at("anchor_failed")
            if last is None or wall() - last > timedelta(hours=1):
                ledger.add_event(
                    "anchor_failed",
                    f"Журнал квитанций не заверен: {type(exc).__name__}; повтор позже",
                )
        except Exception:  # noqa: BLE001
            _log.warning("Журнал квитанций не заверен, событие не записано")
        # Календарь может не принимать новое, но отдавать готовое: старые
        # заверения дозаверяются и в такте, где новое не удалось.
        await _upgrade_tick(ledger, stamper, wall)
        return False
    if seq is not None:
        try:
            ledger.add_event(
                "receipts_anchored", f"Журнал заверен по квитанцию № {seq}"
            )
        except Exception:  # noqa: BLE001 - заверение уже записано, это только отметка
            _log.warning("Журнал заверен, событие об этом не записано")
    return await _upgrade_tick(ledger, stamper, wall)


async def _upgrade_tick(ledger, stamper, wall) -> bool:
    """Дозаверение в том же такте. «Ещё не в блоке» — обычное состояние: ни
    события, ни паузы после сбоя. Сбой сети или базы — пауза и следующий круг."""
    try:
        done, failed = await upgrade_pending(ledger, stamper, wall())
    except Exception:  # noqa: BLE001 - база занята: дозаверение подождёт круг
        _log.warning("Дозаверение журнала не удалось, повтор позже")
        return False
    if failed:
        _log.warning("Календарь не ответил на дозаверение, повтор позже")
    for seq, height in done:
        try:
            # «сообщил»: блок шлюз не проверяет, узла Bitcoin у него нет
            ledger.add_event(
                "anchor_confirmed",
                f"Заверение № {seq}: календарь сообщил блок № {height} в Bitcoin. "
                "Проверка у проверяющего: ots verify",
            )
        except Exception:  # noqa: BLE001 - доказательство уже записано
            _log.warning("Заверение подтверждено, событие об этом не записано")
    return not failed


async def _anchor_loop(ledger, stamper, wall, interval, sleep=asyncio.sleep):
    while True:
        try:
            ok = await anchor_tick(ledger, stamper, wall, interval)
        except Exception:  # noqa: BLE001 - один сбой не останавливает заверение навсегда
            _log.warning("Сбой заверения журнала, повтор на следующем круге")
            ok = False
        pause = min(ANCHOR_CHECK_EVERY_S, max(ANCHOR_IDLE_MIN_S, interval))
        await sleep(pause if ok else max(pause, ANCHOR_RETRY_MIN_S))


async def _audit_loop(auditor, interval, sleep=asyncio.sleep):
    while True:
        await sleep(interval)
        for action in (auditor.run_once, auditor.daily_report):
            try:
                await action()
            except Exception:  # noqa: BLE001 - один сбой не останавливает следующий такт
                # сверка могла упасть как раз из-за занятой базы, и тогда запись
                # о сбое упадёт тоже: цикл это переживает и пробует на следующем такте
                try:
                    auditor.ledger.add_event(
                        "auditor_crashed",
                        "Сбой фоновой сверки, повтор на следующем такте",
                    )
                    auditor.ledger.enqueue_notice(
                        "Сбой фоновой сверки, повтор на следующем такте"
                    )
                except Exception:  # noqa: BLE001
                    _log.warning("Сбой фоновой сверки, событие не записано")


async def _on_start(
    settings: Settings,
    ledger: Ledger,
    gateway: Gateway,
    yookassa,
    wall: Callable[[], datetime],
    probe: bool,
    receipts_on: bool = False,
) -> None:
    # Восстановление здесь, а не в Ledger.__init__: иначе команды revoke и approve
    # отменяли бы живые списания работающего шлюза.
    recovered = ledger.recover_open_charges()
    if receipts_on:
        # после отмены открытых: отменённое списание квитанции и не ждёт
        ledger.note_receipt_gaps()
    if recovered:
        ledger.enqueue_notice(
            f"После перезапуска отменено открытых списаний: {recovered}. "
            "Деньги покупателям возвращены."
        )
    try:
        unpriced = await gateway.unpriced_tools()
    except Exception:  # noqa: BLE001 - недоступный продавец запуску не мешает
        print("продавец сейчас недоступен: список инструментов проверим позже")
    else:
        if unpriced:
            print(
                f"у продавца {len(unpriced)} инструментов без цены: "
                f"{', '.join(unpriced)}"
            )
    if probe:
        try:
            await yookassa.get_payments_list(wall() - timedelta(hours=1))
        except Exception:  # noqa: BLE001
            print("ЮKassa недоступна или токен неверен: платежи могут не работать")
