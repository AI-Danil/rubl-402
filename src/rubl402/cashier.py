"""Кассир: выбор пакета, пополнение, расчёты и запасной режим.

Модель (задача 8) только помогает выбрать пакет и ответить словами; суммы и
зачисления считает этот код. Зачисление по ответу ЮKassa живёт в settlement.py.
"""

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Protocol

from rubl402.auth import RateLimiter, address_key
from rubl402.guard import MAX_DESCRIPTION, GuardError, check_create_payment
from rubl402.ledger import EventThrottle, Ledger, Payment, PaymentInProgress
from rubl402.llm import LLM, LLM_RUN_TIMEOUT_S, ToolAbort, ToolSpec
from rubl402.money import rub_text
from rubl402.prices import Package, PriceList
from rubl402.settlement import check_row
from rubl402.textsafe import clean_model_text
from rubl402.yookassa import (
    YOOKASSA_TIMEOUT_S,
    CreateRejected,
    ReceiptRequired,
    YooKassa,
    YooKassaBadReply,
    YooKassaError,
    YooKassaUnavailable,
)

_log = logging.getLogger(__name__)

CREATES_PER_HOUR_PER_SOURCE = 3  # созданий с одного адреса для счетов без зачислений
EMERGENCY_CREATES_PER_HOUR = 300  # аварийный общий предел
CHECKS_PER_MINUTE_PER_SOURCE = 30  # проверок оплаты с одного адреса (без зачислений)
EMERGENCY_CHECKS_PER_MINUTE = 600  # аварийный общий предел проверок
CREDITED_WINDOW_S = 900  # окно ответа «зачислено»
CREATING_TTL = timedelta(minutes=1)  # срок до уведомления о неизвестном исходе
INVOICE_TTL = timedelta(days=7)  # срок счёта
DESCRIPTION_PREFIX = "Рубль-402"
TOPUP_MODES = ("payment", "invoice")

MAX_TRACKED = 10_000
EVENT_EVERY_S = 60
NOTICE_EVERY_S = 3600
LLM_RUNS_PER_HOUR = 10
SHARED_LLM_RUNS_PER_HOUR = 30

if CREATING_TTL.total_seconds() <= YOOKASSA_TIMEOUT_S:  # без assert: его вырезает -O
    raise RuntimeError("CREATING_TTL должен быть больше таймаута вызова ЮKassa")

_CREATING = "платёж уже создаётся, повторите через минуту"
_WAITING = "платёж ждёт оплаты"
_NEEDS_OWNER = "платёж требует проверки владельца"
_CHECKING = (
    "Оплата проверяется. Если уже оплатили, повторно не платите — "
    "повторите вызов через 10 секунд."
)
_YK_DOWN_PENDING = (
    "Оплата проверяется: ЮKassa временно недоступна. Если вы уже оплатили, "
    "повторно платить не нужно — повторите вызов позже."
)
_SHOW = (
    "покажите ссылку человеку, оплачивает он. После оплаты повторите вызов "
    "инструмента, который вернул „нужна оплата“."
)
_SHOW_SENTENCE = (
    "Покажите ссылку человеку, оплачивает он. После оплаты повторите вызов "
    "инструмента, который вернул „нужна оплата“."
)


def own_prefix(tag: str) -> str:
    """Признак платежа этого шлюза: на одном магазине их может быть несколько."""
    return f"{DESCRIPTION_PREFIX} {tag}:"


@dataclass
class TopupResult:
    payment_id: str
    url: str
    amount: int
    message: str
    # True: ожидавший платёж только что зачислен, новый не создавался, url пуст
    credited: bool = False


class TopupUnavailable(Exception):
    """Предел создания платежей исчерпан."""


class PaymentsDisabled(YooKassaUnavailable):
    """Магазин отказывает в создании платежа из-за чека: покупателю — «оплата
    временно недоступна», владельцу — событие и уведомление."""


class Settler(Protocol):
    async def settle_pending(
        self, account_id: int, *, source: str | None = None
    ) -> str:
        """'credited' | 'waiting' | 'checking' | 'canceled' | 'none' | 'unavailable'.

        Исключений не бросает.
        """

    async def topup(
        self,
        account_id: int,
        request: str,
        *,
        source: str | None = None,
        needed: int = 0,
    ) -> TopupResult:
        """needed — цена, на которой этот счёт последним получил «нужна оплата»."""

    async def support(
        self, account_id: int, message: str, *, source: str | None = None
    ) -> str: ...


class Cashier:
    def __init__(
        self,
        llm: LLM | None,
        yk: YooKassa,
        ledger: Ledger,
        prices: PriceList,
        seller_name: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        check_every_s: float = 10,
        topup_mode: str = "payment",
        invoices_enabled: bool = False,
    ) -> None:
        if topup_mode not in TOPUP_MODES:
            raise ValueError(f"topup_mode должен быть одним из {TOPUP_MODES}")
        self._llm = llm
        self._yk = yk
        self._ledger = ledger
        self._prices = prices
        self._seller = seller_name
        self._clock = clock
        self._check_every = check_every_s
        self._mode = topup_mode
        self._invoices_enabled = invoices_enabled
        self._events = EventThrottle(ledger, EVENT_EVERY_S, clock)
        self._create_limits = RateLimiter(CREATES_PER_HOUR_PER_SOURCE, 3600, clock)
        self._create_all = RateLimiter(EMERGENCY_CREATES_PER_HOUR, 3600, clock)
        self._check_limits = RateLimiter(CHECKS_PER_MINUTE_PER_SOURCE, 60, clock)
        self._check_all = RateLimiter(EMERGENCY_CHECKS_PER_MINUTE, 60, clock)
        self._last_check: OrderedDict[int, float] = OrderedDict()
        self._credited_first: OrderedDict[int, float] = OrderedDict()
        self._locks: dict[int, list] = {}
        self._flights: set[asyncio.Task] = set()
        self._orphans: set[asyncio.Task] = set()
        self._notice_at: dict[str, float] = {}
        self._paid_runs = RateLimiter(LLM_RUNS_PER_HOUR, 3600, clock)
        self._free_runs = RateLimiter(SHARED_LLM_RUNS_PER_HOUR, 3600, clock)
        self._source_runs = RateLimiter(5, 3600, clock)
        self._escalations = RateLimiter(1, 3600, clock)
        self._free_escalations = RateLimiter(10, 3600, clock)
        self._llm_warnings = RateLimiter(1, 600, clock)

    # --- служебное ------------------------------------------------------------

    def _event(self, kind: str, text: str, account_id: int | None = None) -> None:
        try:
            self._events.event(kind, text, account_id)
        except Exception:  # noqa: BLE001 - сбой журнала не должен ломать ответ
            _log.warning("не удалось записать событие %s", kind)

    def _alarm(self, text: str, account_id: int | None, kind: str) -> None:
        """Тревога владельцу: событие и очередь уведомлений; сама не падает."""
        self._event(kind, text, account_id)
        try:
            self._ledger.enqueue_notice(text)
        except Exception:  # noqa: BLE001
            _log.warning("не удалось поставить уведомление %s", kind)

    def _alarm_hourly(self, kind: str, text: str, account_id: int | None) -> None:
        self._event(kind, text, account_id)
        now = self._clock()
        last = self._notice_at.get(kind)
        if last is not None and now - last < NOTICE_EVERY_S:
            return
        try:
            self._ledger.enqueue_notice(text)
        except Exception:  # noqa: BLE001
            _log.warning("не удалось поставить уведомление %s", kind)
            return
        self._notice_at[kind] = now

    @asynccontextmanager
    async def _account_lock(self, account_id: int) -> AsyncIterator[None]:
        # Блокировка — удобство, не гарантия: её снимает отмена и не видит второй
        # процесс. Гарантия — уникальный индекс «один открытый платёж на счёт».
        entry = self._locks.setdefault(account_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._locks.pop(account_id, None)

    def _notice_stale(self, account_id: int) -> None:
        """Строка creating старше CREATING_TTL остаётся зарезервированной; владельцу
        один раз сообщается, что платёж мог появиться без ведома шлюза."""
        try:
            row = self._ledger.open_payment(account_id)
            cutoff = datetime.now(UTC) - CREATING_TTL
            if row is not None and row.status == "creating" and row.created_at < cutoff:
                self._ledger.flag_stale_creating(cutoff, account_id)
        except Exception:  # noqa: BLE001
            _log.warning("не удалось проверить зависшее создание платежа")

    # --- проверка ожидающего платежа ---------------------------------------------

    def _check_allowed(self, account_id: int, source: str | None) -> bool:
        now = self._clock()
        last = self._last_check.get(account_id)
        if last is not None and now - last < self._check_every:
            return False
        if not self._ledger.has_credit(account_id):
            key = address_key(source)
            if not self._check_limits.allow(key):
                return False
            if not self._check_all.allow("all"):
                self._check_limits.refund(key)
                return False
        self._last_check[account_id] = now
        self._last_check.move_to_end(account_id)
        while len(self._last_check) > MAX_TRACKED:
            self._last_check.popitem(last=False)
        return True

    async def _pending_outcome(self, row: Payment, source: str | None) -> str:
        """'credited' | 'waiting' | 'checking' | 'canceled' | 'unavailable' | 'invalid'."""
        if not self._check_allowed(row.account_id, source):
            return "checking"
        try:
            outcome = await check_row(self._ledger, self._yk, row, alarm=True)
        except YooKassaUnavailable:
            return "unavailable"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - непредвиденное не должно ронять расчёт
            self._event(
                "cashier_error",
                f"Кассир: проверка платежа упала: {type(exc).__name__}",
                row.account_id,
            )
            return "unavailable"
        return "credited" if outcome == "already" else outcome

    async def settle_pending(
        self, account_id: int, *, source: str | None = None
    ) -> str:
        try:
            self._notice_stale(account_id)
            row = self._ledger.open_payment(account_id)
            if row is None or row.status != "pending":
                return "none"
            outcome = await self._pending_outcome(row, source)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._event(
                "cashier_error",
                f"Кассир: settle_pending упал: {type(exc).__name__}",
                account_id,
            )
            return "unavailable"
        return "unavailable" if outcome == "invalid" else outcome

    # --- пополнение ---------------------------------------------------------------

    def _note_credited(self, row_id: int) -> None:
        now = self._clock()
        self._credited_first.setdefault(row_id, now)
        for key in [
            k for k, t in self._credited_first.items() if now - t >= CREDITED_WINDOW_S
        ]:
            del self._credited_first[key]
        while len(self._credited_first) > MAX_TRACKED:
            self._credited_first.popitem(last=False)

    def _credited_result(self, row: Payment) -> TopupResult:
        return TopupResult(
            row.payment_id or "",
            "",
            row.amount,
            "Платёж зачислен. Платить не нужно: повторите вызов платного "
            "инструмента, который вернул „нужна оплата“.",
            credited=True,
        )

    def _unannounced_credit(self, account_id: int, needed: int) -> TopupResult | None:
        """Зачисление, о котором покупателю ещё не сказали (зачислил Ревизор).

        Сообщить один раз нельзя: потерянный ответ даёт второй платёж. Поэтому
        «зачислено» повторяется в окне CREDITED_WINDOW_S от первого ответа.
        """
        last = self._ledger.last_credited_payment(account_id)
        if last is None or self._ledger.balance(account_id) < needed:
            return None
        if last.credited_at is not None and self._ledger.charged_since(
            account_id, last.credited_at
        ):
            return None  # покупатель уже пользуется балансом: это новое пополнение
        first = self._credited_first.get(last.row_id)
        if first is None:
            if last.credited_at is None:
                return None
            age = (datetime.now(UTC) - last.credited_at).total_seconds()
            if age > CREDITED_WINDOW_S:
                return None  # зачислено давно: это не «только что оплатил»
            self._note_credited(last.row_id)
        elif self._clock() - first >= CREDITED_WINDOW_S:
            return None
        return self._credited_result(last)

    def _waiting_result(self, row: Payment, note: str | None = None) -> TopupResult:
        amount = rub_text(row.amount)
        if note is not None:
            message = note
        elif row.kind == "invoice":
            message = (
                f"Платёж уже создан: счёт ждёт оплаты на {amount}. {_SHOW_SENTENCE}"
            )
        else:
            message = f"Платёж на {amount} ждёт оплаты: {_SHOW}"
        return TopupResult(row.payment_id or "", row.url or "", row.amount, message)

    def _fallback_package(self, needed: int) -> Package:
        """Самый дешёвый пакет не дешевле needed, иначе самый крупный из допустимых.

        Пакет дешевле инструмента даёт петлю «нужна оплата» <-> «зачислено».
        """
        allowed = sorted(
            (p for p in self._prices.packages if p.amount <= self._prices.max_topup),
            key=lambda p: p.amount,
        )
        if not allowed:
            raise GuardError("нет пакетов пополнения")
        for package in allowed:
            if package.amount >= needed:
                return package
        return allowed[-1]

    async def topup(
        self,
        account_id: int,
        request: str,
        *,
        source: str | None = None,
        needed: int = 0,
    ) -> TopupResult:
        """Сначала возвращает исход уже начатого пополнения."""
        async with self._account_lock(account_id):
            self._notice_stale(account_id)
            row = self._ledger.open_payment(account_id)
            if row is not None:
                if row.status == "creating":
                    raise GuardError(_CREATING)
                outcome = await self._pending_outcome(row, source)
                if outcome == "invalid":
                    raise GuardError(_NEEDS_OWNER)
                if outcome in ("waiting", "checking", "unavailable"):
                    note = {
                        "checking": _CHECKING,
                        "unavailable": _YK_DOWN_PENDING,
                    }.get(outcome)
                    return self._waiting_result(row, note)
                if outcome == "credited":
                    self._note_credited(row.row_id)
                    if self._ledger.balance(account_id) >= needed:
                        return self._credited_result(row)
                # canceled или зачислено меньше нужного: нужен новый платёж
            else:
                announced = self._unannounced_credit(account_id, needed)
                if announced is not None:
                    return announced
            if self._allow_llm(account_id, source):
                turn = _CashierTurn(self, account_id, source, needed, allow_create=True)
                await self._run_agent(turn, request)
                if turn.creation is not None:
                    async with asyncio.timeout(YOOKASSA_TIMEOUT_S):
                        return await asyncio.shield(turn.creation)
            return await self._create(
                account_id, self._fallback_package(needed), source, self._mode
            )

    async def create_topup(
        self, account_id: int, package_id: str, *, source: str | None = None
    ) -> TopupResult:
        return await self._create_package(account_id, package_id, source, self._mode)

    async def create_invoice_topup(
        self, account_id: int, package_id: str, *, source: str | None = None
    ) -> TopupResult:
        if not self._invoices_enabled:
            raise GuardError("Выставление отдельного счёта выключено")
        return await self._create_package(account_id, package_id, source, "invoice")

    async def _create_package(
        self, account_id: int, package_id: str, source: str | None, kind: str
    ) -> TopupResult:
        package = self._prices.package(package_id)
        if package is None:
            raise GuardError("нет такого пакета пополнения")
        async with self._account_lock(account_id):
            self._notice_stale(account_id)
            return await self._create(account_id, package, source, kind)

    async def support(
        self, account_id: int, message: str, *, source: str | None = None
    ) -> str:
        """Первая строка со статусом строится из журнала после последней проверки."""
        outcome = await self.settle_pending(account_id, source=source)
        answer = ""
        if self._allow_llm(account_id, source):
            turn = _CashierTurn(self, account_id, source, 0, allow_create=False)
            answer = clean_model_text(await self._run_agent(turn, message), 1000)
            if turn.last_outcome == "credited":
                outcome = "credited"
        row = self._ledger.open_payment(account_id)
        parts = [f"Баланс: {rub_text(self._ledger.balance(account_id))}."]
        if row is not None and row.status == "creating":
            parts.append("Платёж создаётся, повторите вопрос через минуту.")
        elif row is not None:
            parts.append(f"Платёж на {rub_text(row.amount)} ждёт оплаты.")
        elif outcome == "credited":
            parts.append("Оплата получена и зачислена.")
        parts.append("Если вопрос не решён, напишите владельцу сервиса.")
        status = " ".join(parts)
        return f"{status}\nОтвет помощника: {answer}" if answer else status

    def _allow_llm(self, account_id: int, source: str | None) -> bool:
        if self._llm is None:
            return False
        if self._ledger.has_credit(account_id):
            allowed = self._paid_runs.allow(account_id)
        else:
            key = address_key(source)
            if self._create_limits.full(key) or self._create_all.full("all"):
                return False
            allowed = not self._free_runs.full("all") and self._source_runs.allow(key)
            if allowed:
                self._free_runs.allow("all")
        if not allowed:
            self._event(
                "llm_budget_exceeded", "Достигнут часовой предел модели", account_id
            )
        return allowed

    async def _run_agent(self, turn: "_CashierTurn", request: str) -> str:
        if self._llm is None:
            return ""
        system = (
            "Ты Кассир рублёвого MCP-шлюза. Суммы, баланс и статус бери из инструментов. "
            "Для пополнения получи list_packages, выбери самый дешёвый пакет, покрывающий "
            "запрос покупателя с учётом баланса, цены и числа вызовов, и вызови create_topup "
            "ровно один раз. Когда инструмент недоступен, отвечай на вопрос поддержки. "
            "Оплату подтверждает только ЮKassa."
        )
        if self._invoices_enabled and turn.allow_create:
            system += (
                " Если покупатель явно попросил выставить счёт, используй "
                "create_invoice_topup вместо create_topup, только один раз."
            )

        def report(name: str, exc: BaseException) -> None:
            self._event("tool_error", f"{name}: {type(exc).__name__}", turn.account_id)

        try:
            async with asyncio.timeout(LLM_RUN_TIMEOUT_S):
                return await self._llm.run(
                    system, request[:1000], turn.tools(), on_tool_error=report
                )
        except _GuardFallback:
            return ""
        except ToolAbort as exc:
            if exc.__cause__ is not None:
                raise exc.__cause__
            raise
        except Exception:  # noqa: BLE001 - любая ошибка модели включает запасной режим
            if turn.creation is None and self._llm_warnings.allow("all"):
                self._event("llm_down", "Модель недоступна, включён запасной режим")
            return ""

    # --- создание платежа ----------------------------------------------------------

    async def _create(
        self, account_id: int, package: Package, source: str | None, kind: str
    ) -> TopupResult:
        """Цепочка идёт отдельной задачей под shield: отмена запроса её не обрывает,
        и строка в Журнале не теряет платёж, уже созданный в ЮKassa."""
        task = asyncio.create_task(
            self._create_chain(account_id, package, source, kind)
        )
        self._flights.add(task)
        task.add_done_callback(self._chain_done)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                self._report_orphan(task)
            else:
                self._orphans.add(task)
            raise

    async def drain(self, timeout: float = YOOKASSA_TIMEOUT_S + 5) -> None:
        """При остановке: дождаться начатого создания платежа, затем закрывать базу."""
        if self._flights:
            await asyncio.wait(set(self._flights), timeout=timeout)

    def _chain_done(self, task: asyncio.Task) -> None:
        self._flights.discard(task)
        if task in self._orphans:
            self._orphans.discard(task)
            self._report_orphan(task)
        elif not task.cancelled():
            task.exception()  # прочитано: ждущий получил исключение сам

    def _report_orphan(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._event(
                "cashier_error",
                f"Кассир: создание платежа упало без ждущего: {type(exc).__name__}",
            )

    def _description(self, row_id: int | None) -> str:
        number = f" #{row_id}" if row_id is not None else ""
        tag = self._ledger.gateway_tag()
        return f"{own_prefix(tag)} пополнение{number}, {self._seller}"[:MAX_DESCRIPTION]

    async def _create_chain(
        self, account_id: int, package: Package, source: str | None, kind: str
    ) -> TopupResult:
        key = address_key(source)
        spent = False
        if not self._ledger.has_credit(account_id):
            if not self._create_limits.allow(key):
                raise TopupUnavailable("предел создания платежей исчерпан")
            if not self._create_all.allow("all"):
                self._create_limits.refund(key)
                raise TopupUnavailable("общий предел создания платежей исчерпан")
            spent = True

        def refund() -> None:
            if spent:
                self._create_limits.refund(key)
                self._create_all.refund("all")

        try:
            check_create_payment(
                self._prices,
                self._ledger,
                account_id,
                package.amount,
                self._description(None),
            )
            try:
                row_id = self._ledger.reserve_payment(
                    account_id, package.amount, kind=kind
                )
            except PaymentInProgress:
                open_row = self._ledger.open_payment(account_id)
                creating = open_row is not None and open_row.status == "creating"
                raise GuardError(_CREATING if creating else _WAITING) from None
        except BaseException:
            refund()  # создания в ЮKassa не было
            raise
        try:
            remote_id, url = await self._remote_create(row_id, package, kind)
        except ReceiptRequired:
            self._ledger.fail_payment(row_id)
            refund()
            self._alarm_hourly(
                "receipt_required",
                "ЮKassa отказывает в создании платежа из-за чека (receipt): его нет "
                "или он заполнен не так. Пополнение временно недоступно; задайте "
                "ставку НДС магазина в YOOKASSA_RECEIPT_VAT_CODE и сверьте её и "
                "систему налогообложения с настройками магазина.",
                account_id,
            )
            raise PaymentsDisabled("оплата временно недоступна") from None
        except CreateRejected:
            self._ledger.fail_payment(row_id)
            refund()
            raise
        except (YooKassaUnavailable, YooKassaBadReply) as exc:
            # создан ли платёж — неизвестно: строка остаётся creating, предел потрачен
            self._event(
                "create_unknown",
                f"создание платежа без ответа ({type(exc).__name__}): строка "
                f"{row_id} ждёт сверки или решения владельца",
                account_id,
            )
            raise
        return self._finish(row_id, remote_id, url, package, kind, account_id)

    async def _remote_create(
        self, row_id: int, package: Package, kind: str
    ) -> tuple[str, str | None]:
        if kind == "invoice":
            cart = [
                {
                    "description": package.title[:MAX_DESCRIPTION],
                    "price": package.amount,
                    "quantity": 1,
                }
            ]
            invoice = await self._yk.create_invoice(
                package.amount,
                self._description(row_id),
                cart,
                datetime.now(UTC) + INVOICE_TTL,
            )
            return invoice.id, invoice.url
        info = await self._yk.create_payment(package.amount)
        return info.id, info.confirmation_url

    def _finish(
        self,
        row_id: int,
        remote_id: str,
        url: str | None,
        package: Package,
        kind: str,
        account_id: int,
    ) -> TopupResult:
        try:
            attached = self._ledger.attach_payment(row_id, remote_id, url or "")
            if not url:
                self._ledger.fail_payment(row_id)
        except Exception as exc:
            self._alarm(
                f"Не удалось записать платёж {remote_id} в Журнал "
                f"({type(exc).__name__}): ссылка покупателю не выдана; проверьте "
                "кабинет ЮKassa.",
                account_id,
                "attach_failed",
            )
            raise
        if not url:
            self._alarm(
                f"Платёж {remote_id} создан без ссылки на оплату: покупателю она "
                "не выдана; если он будет оплачен, его зачислит Ревизор при сверке.",
                account_id,
                "payment_without_url",
            )
            raise YooKassaError("ЮKassa создала платёж без ссылки на оплату")
        if not attached:
            self._alarm(
                f"Платёж {remote_id} не выдан покупателю; если он будет оплачен, "
                "его зачислит Ревизор при сверке.",
                account_id,
                "payment_not_issued",
            )
            raise YooKassaError("строка платежа закрыта до ответа ЮKassa")
        amount = rub_text(package.amount)
        if kind == "invoice":
            message = f"Счёт на {amount}: {_SHOW}"
        else:
            message = f"Пополнение на {amount}: {_SHOW}"
        return TopupResult(remote_id, url, package.amount, message)


class _GuardFallback(ToolAbort):
    """Два отказа Стража: дальнейший выбор пакета выполняет код."""


class _CashierTurn:
    """Состояние одного запроса. Модели доступны только описанные здесь действия."""

    def __init__(
        self,
        cashier: Cashier,
        account_id: int,
        source: str | None,
        needed: int,
        *,
        allow_create: bool,
    ) -> None:
        self.cashier = cashier
        self.account_id = account_id
        self.source = source
        self.needed = needed
        self.allow_create = allow_create
        self.creation: asyncio.Task[TopupResult] | None = None
        self.refusals = 0
        self.escalated = False
        self.last_outcome = ""

    def tools(self) -> list[ToolSpec]:
        def spec(name, description, handler, field=None):
            properties = {field: {"type": "string"}} if field else {}
            schema = {
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            }

            async def checked(args):
                if set(args) != set(properties) or not all(
                    isinstance(v, str) for v in args.values()
                ):
                    raise ValueError("Неверные аргументы")
                self.cashier._ledger.add_event("cashier_tool", name, self.account_id)
                return await handler(**args)

            return ToolSpec(name, description, schema, checked)

        tools = [
            spec(
                "list_packages",
                "Пакеты, цены вызовов, баланс и необходимая сумма",
                self._packages,
            ),
            spec("my_balance", "Остаток средств", self._balance),
            spec("check_my_payment", "Проверить статус оплаты", self._check),
            spec("escalate", "Передать вопрос владельцу", self._escalate, "reason"),
        ]
        if self.allow_create:
            tools.append(
                spec(
                    "create_topup",
                    "Создать пополнение выбранного пакета",
                    partial(self._create, kind=self.cashier._mode),
                    "package_id",
                )
            )
            if self.cashier._invoices_enabled:
                tools.append(
                    spec(
                        "create_invoice_topup",
                        "Выставить счёт ЮKassa на выбранный пакет",
                        partial(self._create, kind="invoice"),
                        "package_id",
                    )
                )
        return tools

    async def _packages(self) -> str:
        prices = self.cashier._prices
        balance = self.cashier._ledger.balance(self.account_id)
        allowed = [p for p in prices.packages if p.amount <= prices.max_topup]
        sufficient = [p for p in allowed if p.amount + balance >= self.needed]
        packages = ", ".join(
            f"{p.id}: {p.title}, {rub_text(p.amount)}" for p in sufficient or allowed
        )
        costs = ", ".join(
            f"{name}: {rub_text(price)}" for name, price in prices.tools.items()
        )
        return f"Пакеты: {packages}. Цены за вызов: {costs}. Баланс: {rub_text(balance)}. Цена запрошенного вызова: {rub_text(self.needed)}."

    async def _balance(self) -> str:
        return rub_text(self.cashier._ledger.balance(self.account_id))

    async def _check(self) -> str:
        self.last_outcome = await self.cashier.settle_pending(
            self.account_id, source=self.source
        )
        return self.last_outcome

    async def _escalate(self, reason: str) -> str:
        c = self.cashier
        free = not c._ledger.has_credit(self.account_id)
        if (
            self.escalated
            or (free and c._free_escalations.full("all"))
            or not c._escalations.allow(self.account_id)
        ):
            return "Предел обращений исчерпан"
        if free:
            c._free_escalations.allow("all")
        self.escalated = True
        c._ledger.enqueue_notice(
            "Вопрос покупателя (ответ помощника): " + clean_model_text(reason, 500)
        )
        c._event("escalation", "Вопрос покупателя передан владельцу", self.account_id)
        return "Вопрос передан владельцу"

    async def _create(self, package_id: str, *, kind: str) -> str:
        if self.creation is not None:
            return "Платёж уже создан"
        try:
            package = self.cashier._prices.package(package_id)
            if package is None:
                raise GuardError("Нет такого пакета")
            self.creation = asyncio.create_task(
                self.cashier._create(self.account_id, package, self.source, kind)
            )
            # Ссылка на задачу сохраняется до выдачи результата даже при таймауте модели.
            self.creation.add_done_callback(
                lambda t: t.exception() if not t.cancelled() else None
            )
            await asyncio.shield(self.creation)
        except GuardError:
            self.creation = None
            self.refusals += 1
            if self.refusals >= 2:
                raise _GuardFallback from None
            return "Страж отклонил пакет. Выберите допустимый пакет."
        except Exception as exc:
            raise ToolAbort from exc
        return "Платёж создан"
