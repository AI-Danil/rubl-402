"""Шлюзы продавцов: сборка при первом обращении, не больше N одновременно.

У каждого продавца своё приложение build_app со своим журналом. Одновременно
два приложения на одном ledger.db жить не могут: при старте второго
восстановление открытых списаний отменило бы списания первого. Поэтому замена
и вытеснение идут под замком продавца: сначала старое приложение
доделывает начатое и закрывается, потом собирается новое.
"""

import asyncio
import contextlib
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from httpcore2 import AsyncNetworkBackend

from rubl402.anchor import parse_urls
from rubl402.app import _public_base, build_app
from rubl402.config import Settings, parse_anchor_interval
from rubl402.demo.probe import Examples, Resolver, system_resolver
from rubl402.demo.yookassa_stub import FakeYooKassa
from rubl402.gateway import UPSTREAM_TIMEOUT_S
from rubl402.prodamus import NOTIFY_PATH
from rubl402.saas.store import ControlDB
from rubl402.saas.transport import checked_transport
from rubl402.upstream import McpUpstream

MAX_ACTIVE = 50
CLOSE_WAIT_S = 30
AUDIT_INTERVAL_S = 300.0
ANCHOR_INTERVAL_ENV = "RECEIPT_ANCHOR_INTERVAL_SECONDS"


class NotConfigured(Exception):
    """У продавца ещё нет сервера и прайса или не хватает токена ЮKassa."""


@dataclass
class Entry:
    app: object
    settings: Settings = field(repr=False)
    transport: object
    stop: asyncio.Event
    task: asyncio.Task
    seller_id: int
    provider_transport: object | None = None
    inflight: int = 0
    last_used: float = 0.0
    idle: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def ledger(self):
        return self.app.state.ledger

    async def close(self) -> None:
        # дать закончиться начатым вызовам, потом закрыть приложение
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_WAIT_S):
                await self.idle.wait()
        self.stop.set()
        with contextlib.suppress(Exception):
            async with asyncio.timeout(CLOSE_WAIT_S):
                await self.task
        with contextlib.suppress(Exception):
            await self.transport.close_for_real()
        if self.provider_transport is not None:
            with contextlib.suppress(Exception):
                await self.provider_transport.close_for_real()


class GatewayRegistry:
    def __init__(
        self,
        db: ControlDB,
        data_dir: Path,
        *,
        public_host: str,
        bind_host: str,
        bind_port: int,
        examples: Examples | None = None,
        resolver: Resolver = system_resolver,
        inner_backend: AsyncNetworkBackend | None = None,
        max_active: int = MAX_ACTIVE,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] | None = None,
        prodamus_transport=None,
        receipt_secret: str = "",
        anchor_urls: str = "",
        anchor_interval: float | None = None,
    ) -> None:
        # Адреса и интервал проверяются здесь, при запуске сервиса: шлюз продавца
        # собирается при первом обращении, и ошибка настройки там роняла бы
        # шлюзы всех продавцов вместо отказа запуска.
        if anchor_urls:
            parse_urls("RECEIPT_ANCHOR_URLS", anchor_urls)
        self._anchor_urls = anchor_urls
        raw = "86400" if anchor_interval is None else repr(float(anchor_interval))
        self._anchor_interval = parse_anchor_interval(ANCHOR_INTERVAL_ENV, raw)
        self._prodamus_transport = prodamus_transport  # подмена сети в тестах
        self._receipt_secret = receipt_secret
        self._db = db
        self._dir = data_dir
        self._public_host = public_host
        self._bind = (bind_host, bind_port)
        self._examples = examples or Examples()
        self._resolver = resolver
        self._inner = inner_backend
        self._max = max_active
        self._clock = monotonic
        self._wall = wall or (lambda: datetime.now(UTC))
        self._entries: OrderedDict[int, Entry] = OrderedDict()
        self._locks: dict[int, asyncio.Lock] = {}
        # тестовые счета ЮKassa живут, пока жив процесс: пересборка шлюза
        # (смена цен, вытеснение) их не теряет
        self._fakes: dict[int, FakeYooKassa] = {}

    def notify_url(self, slug: str) -> str:
        """Адрес, который продавец вписывает в настройки Продамуса."""
        base = _public_base(
            Settings(public_host=self._public_host), self._bind[0], self._bind[1]
        )
        return f"{base}/s/{slug}{NOTIFY_PATH}"

    def paths(self, seller_id: int) -> tuple[Path, Path]:
        folder = self._dir / "sellers" / str(seller_id)
        return folder / "ledger.db", folder / "prices.json"

    def fake(self, seller_id: int) -> FakeYooKassa:
        return self._fakes.setdefault(seller_id, FakeYooKassa())

    def active(self) -> int:
        return len(self._entries)

    def _lock(self, seller_id: int) -> asyncio.Lock:
        return self._locks.setdefault(seller_id, asyncio.Lock())

    @asynccontextmanager
    async def acquire(self, seller_id: int) -> AsyncIterator[Entry]:
        """Приложение продавца на время запроса; NotConfigured — шлюз не собрать."""
        async with self._lock(seller_id):
            entry = self._entries.get(seller_id)
            if entry is None:
                entry = await self._build(seller_id)
                self._entries[seller_id] = entry
            self._entries.move_to_end(seller_id)
            entry.inflight += 1
            entry.idle.clear()
            entry.last_used = self._clock()
        try:
            yield entry
        finally:
            entry.inflight -= 1
            entry.last_used = self._clock()
            if entry.inflight == 0:
                entry.idle.set()
        await self._trim(seller_id)

    async def invalidate(self, seller_id: int) -> None:
        """Настройки изменились: следующий запрос соберёт приложение заново."""
        async with self._lock(seller_id):
            entry = self._entries.pop(seller_id, None)
            if entry is not None:
                await entry.close()

    async def _trim(self, keep: int) -> None:
        while len(self._entries) > self._max:
            victim = next(
                (
                    sid
                    for sid, e in self._entries.items()
                    if sid != keep and e.inflight == 0
                ),
                None,
            )
            if victim is None:
                return  # все заняты: превышение временное
            async with self._lock(victim):
                entry = self._entries.get(victim)
                if entry is None or entry.inflight:
                    continue
                del self._entries[victim]
                await entry.close()

    async def close(self) -> None:
        for seller_id in list(self._entries):
            await self.invalidate(seller_id)

    async def _build(self, seller_id: int) -> Entry:
        gw = self._db.gateway(seller_id)
        ledger_path, prices_path = self.paths(seller_id)
        if not gw.upstream_url or not prices_path.is_file():
            raise NotConfigured
        test = gw.mode == "test"
        prodamus = gw.mode == "prodamus"
        yk_token = "" if test or prodamus else self._db.yookassa_token(gw)
        prodamus_key = self._db.prodamus_secret(gw) if prodamus else ""
        if prodamus and not (prodamus_key and gw.prodamus_form_url):
            raise NotConfigured
        if not test and not prodamus and not yk_token:
            raise NotConfigured
        ledger_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        up_token = self._db.upstream_token(gw)
        settings = Settings(
            yookassa_mcp_token=yk_token,
            upstream_url=gw.upstream_url,
            upstream_token=up_token,
            db_path=str(ledger_path),
            prices_path=str(prices_path),
            seller_name=gw.seller_name,
            # и тестовый, и боевой режим пополняют счётом; Продамус — ссылкой на оплату
            topup_mode="payment" if prodamus else "invoice",
            public_host=self._public_host,
            audit_interval_seconds=AUDIT_INTERVAL_S,
            payment_provider="prodamus" if prodamus else "yookassa",
            prodamus_form_url=gw.prodamus_form_url,
            prodamus_secret_key=prodamus_key,
            receipt_secret_key=self._receipt_secret,
            receipt_anchor_urls=self._anchor_urls if self._receipt_secret else "",
            receipt_anchor_interval_seconds=self._anchor_interval,
        )
        provider_transport = None
        if prodamus and self._prodamus_transport is None:
            provider_transport = checked_transport(
                gw.prodamus_form_url,
                resolver=self._resolver,
                examples=self._examples,
                inner_backend=self._inner,
            )
        transport = checked_transport(
            gw.upstream_url,
            resolver=self._resolver,
            examples=self._examples,
            inner_backend=self._inner,
        )
        app = None
        try:
            app = build_app(
                settings,
                yookassa=self.fake(seller_id) if test else None,
                # кассир по правилу: сервис не тратит деньги на модель
                llm=None,
                upstream=McpUpstream(
                    gw.upstream_url,
                    up_token or None,
                    timeout=UPSTREAM_TIMEOUT_S,
                    transport=transport,
                ),
                bind_host=self._bind[0],
                bind_port=self._bind[1],
                notify_url=self.notify_url(gw.slug),
                prodamus_transport=self._prodamus_transport or provider_transport,
                # в тестовом режиме продавца платежи принимает заглушка ЮKassa
                livemode=not test,
            )
            stop, ready = asyncio.Event(), asyncio.Event()

            async def hold():
                # контекст жизни приложения входит и выходит в одной задаче
                async with app.router.lifespan_context(app):
                    ready.set()
                    await stop.wait()

            task = asyncio.create_task(hold())
            waiter = asyncio.create_task(ready.wait())
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if task.done():
                task.result()
                raise RuntimeError("шлюз продавца не запустился")
        except BaseException:
            await transport.close_for_real()
            if provider_transport is not None:
                await provider_transport.close_for_real()
            raise
        entry = Entry(
            app, settings, transport, stop, task, seller_id, provider_transport
        )
        entry.idle.set()
        entry.last_used = self._clock()
        return entry
