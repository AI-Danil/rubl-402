"""Логика шлюза: список инструментов, платный вызов, свои инструменты.

Инвариант денег: после `charge` любой исход кончается ровно одним из двух:
`close_charge` (покупатель получил результат) или `reverse` (не получил).
Закрытие фиксируется в SQLite раньше, чем результат уходит покупателю.
Отмена запроса покупателем после отправки продавцу вызов не обрывает.
"""

import asyncio
import json
import logging
import time
from collections import OrderedDict
from datetime import UTC, datetime

from rubl402.auth import address_key
from rubl402.cashier import Settler, TopupUnavailable
from rubl402.guard import GuardError
from rubl402.ledger import MAX_TEXT, EventThrottle, InsufficientFunds, Ledger
from rubl402.money import rub_text
from rubl402.prices import PriceList
from rubl402.receipts import META_KEY, ReceiptSigner, digest
from rubl402.upstream import CallOutcome, ToolDef, Upstream, UpstreamError
from rubl402.yookassa import YooKassaUnavailable, check_email, payer

SERVICE_TOOLS = ("r402_balance", "r402_topup", "r402_support")
# весь префикс занят шлюзом: такие инструменты продавца скрываются и не вызываются
SERVICE_PREFIX = "r402_"
MAX_UPSTREAM_BYTES = 262144
UPSTREAM_TIMEOUT_S = 60
MAX_DESCRIPTION = 1000
MAX_NEEDED_ACCOUNTS = 10000
EVENT_EVERY_S = 60.0
NOTICE_EVERY_S = 3600.0
PART_TYPES = frozenset({"image", "audio", "resource", "resource_link"})
# Пределы одновременных вызовов продавца. Модульные константы читаются в момент
# вызова: тесты и владелец меняют их, не пересобирая шлюз.
MAX_CONCURRENT_UPSTREAM = 64
MAX_CONCURRENT_PER_ACCOUNT = 8
MAX_CONCURRENT_FREE_TOTAL = 16  # для счетов без единого зачисления
MAX_CONCURRENT_FREE_PER_ADDRESS = 4

_log = logging.getLogger(__name__)

_NO_TOOL = "такого инструмента нет"
_YK_DOWN = "оплата временно недоступна, баланс продолжает работать"
_TOPUP_LIMIT = "пополнение временно недоступно, повторите позже"
_NEED_EMAIL = (
    "для кассового чека нужна почта плательщика: спросите её у пользователя "
    "и передайте аргументом email"
)
_CASHIER_FAILED = {
    "topup": "не удалось создать платёж, повторять не нужно: владелец уведомлён",
    "support": "не удалось получить ответ, владелец уведомлён",
}


def _error(text: str, structured: dict | None = None) -> CallOutcome:
    return CallOutcome(text, True, structured)


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())[:MAX_DESCRIPTION]


class Gateway:
    def __init__(
        self,
        ledger: Ledger,
        prices: PriceList,
        upstream: Upstream,
        cashier: Settler,
        *,
        upstream_timeout: float = UPSTREAM_TIMEOUT_S,
        free_per_address: int | None = None,
        receipts: ReceiptSigner | None = None,
        livemode: bool = False,
        payer_email: bool = False,
    ) -> None:
        # Строка "false" из настроек истинна и молча сделала бы тестовый шлюз
        # боевым, поэтому принимается только настоящий bool.
        if not isinstance(livemode, bool):
            raise TypeError("livemode: нужно True или False")
        self._ledger = ledger
        self._prices = prices
        self._upstream = upstream
        self._cashier = cashier
        self._payer_email = payer_email  # магазин пробивает чек: нужна почта
        self._timeout = upstream_timeout
        self._events = EventThrottle(ledger, EVENT_EVERY_S)
        self._clock = time.monotonic
        self._notice_at: dict[str, float] = {}
        # цена, на которой счёт последним получил «нужна оплата»
        self._needed: OrderedDict[int, int] = OrderedDict()
        self._flights: set[asyncio.Task] = set()
        self._free_per_address = free_per_address
        self._receipts = receipts
        # Попадает в тело квитанции под подпись. По умолчанию False: шлюз, которому
        # забыли сказать режим, выдаёт квитанции «деньги ненастоящие», а не наоборот.
        self._livemode = livemode
        # Квитанции этого шлюза выдаются по одной. Цепочку бережёт не этот замок, а
        # сверка головы при вставке (Ledger.add_receipt); замок нужен, чтобы
        # одновременные вызовы не подписывали по одной и той же голове (все, кроме
        # одного, переподписывали бы зря) и не занимали ожиданием все потоки пула.
        self._receipt_turn = asyncio.Lock()
        # занятые слоты продавца: всего, по счетам и (для счетов без зачислений) по адресам
        self._slots_total = 0
        self._slots_account: dict[int, int] = {}
        self._slots_free_total = 0
        self._slots_free_address: dict[str, int] = {}
        self._unreversed: set[int] = set()

    # --- служебное -----------------------------------------------------------

    def _event(self, kind: str, text: str, account_id: int | None = None) -> None:
        try:
            self._events.event(kind, text, account_id)
        except Exception:  # noqa: BLE001 - сбой журнала не должен ломать ответ
            _log.warning("не удалось записать событие %s", kind)

    def _notify_owner(self, kind: str, text: str) -> bool:
        """Уведомление владельцу — не чаще раза в час на вид. True: оно в очереди."""
        now = self._clock()
        last = self._notice_at.get(kind)
        if last is not None and now - last < NOTICE_EVERY_S:
            return True  # уже в очереди недавно
        try:
            self._ledger.enqueue_notice(text[:MAX_TEXT])
        except Exception:  # noqa: BLE001
            _log.warning("не удалось поставить уведомление %s", kind)
            return False
        self._notice_at[kind] = now
        return True

    def _remember_needed(self, account_id: int, price: int) -> None:
        self._needed[account_id] = price
        self._needed.move_to_end(account_id)
        while len(self._needed) > MAX_NEEDED_ACCOUNTS:
            self._needed.popitem(last=False)

    # --- список инструментов -------------------------------------------------

    def own_tools(self) -> list[ToolDef]:
        """Свои инструменты шлюза: список, который есть даже без продавца."""
        return self._own_tools()

    def _own_tools(self) -> list[ToolDef]:
        def schema(prop: str | None) -> dict:
            if prop is None:
                return {"type": "object", "properties": {}}
            return {
                "type": "object",
                "properties": {prop: {"type": "string"}},
                "required": [prop],
            }

        return [
            ToolDef(
                "r402_balance",
                "Показать баланс предоплаченного счёта.",
                schema(None),
            ),
            self._topup_tool(schema("request")),
            ToolDef(
                "r402_support",
                "Вопрос об оплате, балансе или списании.",
                schema("message"),
            ),
        ]

    def _topup_tool(self, input_schema: dict) -> ToolDef:
        text = (
            "Пополнить баланс: вернёт ссылку на оплату. "
            "Аргумент request — желаемая сумма или пожелание словами."
        )
        if self._payer_email:
            text += (
                " Аргумент email — почта плательщика: на неё придёт кассовый чек."
                " Спросите её у пользователя, не подставляйте свою."
            )
            input_schema["properties"]["email"] = {"type": "string"}
            input_schema["required"].append("email")
        return ToolDef("r402_topup", text, input_schema)

    def _sold(self, tool: ToolDef) -> int | None:
        if tool.name.startswith(SERVICE_PREFIX):
            return None
        return self._prices.price(tool.name)

    async def list_tools(self) -> list[ToolDef]:
        tools = self._own_tools()
        for tool in await self._upstream.list_tools():
            price = self._sold(tool)
            if price is None:
                continue
            description = _one_line(tool.description)
            if price > 0:
                line = f"Цена: {rub_text(price)} за вызов"
                description = f"{description}\n{line}" if description else line
            tools.append(ToolDef(tool.name, description, tool.input_schema))
        return tools

    async def unpriced_tools(self) -> list[str]:
        return [
            t.name
            for t in await self._upstream.list_tools()
            if not t.name.startswith(SERVICE_PREFIX)
            and self._prices.price(t.name) is None
        ]

    # --- вызов ---------------------------------------------------------------

    async def call(
        self,
        account_id: int,
        name: str,
        arguments: dict,
        *,
        source: str | None = None,
    ) -> CallOutcome:
        arguments = {} if arguments is None else arguments
        if name in SERVICE_TOOLS:
            out = await self._service(account_id, name, arguments, source)
            if out.is_error and "повторите" in out.text and name not in out.text:
                # агент должен знать, какой инструмент повторять, а не угадывать
                return CallOutcome(
                    f"{out.text} (повторять инструмент {name})",
                    True,
                    out.structured,
                    out.parts,
                )
            return out
        price = None if name.startswith(SERVICE_PREFIX) else self._prices.price(name)
        if price is None:
            return _error(_NO_TOOL)
        if price == 0:
            return await self._free_call(account_id, name, arguments, source)
        return await self._paid_call(account_id, name, arguments, price, source)

    async def _free_call(
        self, account_id: int, name: str, arguments: dict, source: str | None
    ) -> CallOutcome:
        slot = self._acquire(account_id, source)
        if slot is None:
            return self._busy(name)
        try:
            return await self._free_call_in_slot(account_id, name, arguments)
        finally:
            self._release(slot)

    async def _free_call_in_slot(
        self, account_id: int, name: str, arguments: dict
    ) -> CallOutcome:
        try:
            async with asyncio.timeout(self._timeout):
                reply = await self._upstream.call(name, arguments)
            problem = self._check_reply(reply)
        except Exception as exc:  # noqa: BLE001
            kind, text = self._classify(exc)
            self._event(kind, f"{name}: {text}", account_id)
            return _error("продавец не ответил, повторите вызов позже")
        if problem is not None:
            self._event(problem[0], f"{name}: {problem[1]}", account_id)
            return _error("продавец вернул непригодный ответ, повторите вызов позже")
        return self._deliver(reply)

    async def _paid_call(
        self,
        account_id: int,
        name: str,
        arguments: dict,
        price: int,
        source: str | None,
    ) -> CallOutcome:
        status = "none"
        if self._ledger.balance(account_id) < price:
            status = await self._settle(account_id, source)
        entry_id = None
        if self._ledger.balance(account_id) >= price:
            try:
                entry_id = self._ledger.charge(account_id, price, name)
            except InsufficientFunds:
                entry_id = None
        if entry_id is None:
            return self._payment_required(account_id, name, price, status)
        # слот после charge: оплативший уходит из корзины без зачислений; «занято»
        # после charge — отмена списания, продавец не вызывался
        slot = self._acquire(account_id, source)
        if slot is None:
            self._reverse(account_id, entry_id)
            return self._busy(name)
        # С создания задачи вызов продавца принадлежит ей: отмена покупателя её не
        # обрывает, исход (close_charge или reverse) она записывает сама.
        task = asyncio.create_task(
            self._execute(account_id, name, arguments, price, entry_id)
        )
        self._flights.add(task)
        task.add_done_callback(self._flights.discard)
        # слот освобождается по окончании вызова продавца, а не по отмене покупателя
        task.add_done_callback(lambda _t: self._release(slot))
        # Задача, отменённая до первого шага, тело не выполняет и сама ничего не
        # вернёт: возврат делает обратный вызов (повтор безопасен).
        task.add_done_callback(
            lambda t: t.cancelled() and self._reverse(account_id, entry_id)
        )
        return await asyncio.shield(task)

    def _classify(self, exc: BaseException) -> tuple[str, str]:
        if isinstance(exc, TimeoutError):
            return "upstream_down", f"продавец не ответил за {self._timeout:g} с"
        if isinstance(exc, UpstreamError):
            return "upstream_down", f"продавец недоступен: {exc}"[:300]
        return "upstream_error", f"сбой при вызове продавца: {type(exc).__name__}"

    @staticmethod
    def _check_reply(reply: CallOutcome) -> tuple[str, str] | None:
        """None — ответ можно продавать. Иначе (вид события, текст для покупателя)."""
        if reply.is_error:
            return "upstream_error", "продавец вернул ошибку"
        parts = reply.parts or []
        for part in parts:
            if not isinstance(part, dict) or part.get("type") not in PART_TYPES:
                return (
                    "upstream_bad_reply",
                    "ответ продавца содержит часть неизвестного типа",
                )
        size = len(reply.text.encode("utf-8"))
        if reply.structured is not None:
            size += len(
                json.dumps(reply.structured, ensure_ascii=False).encode("utf-8")
            )
        for part in parts:
            size += len(json.dumps(part, ensure_ascii=False).encode("utf-8"))
        if size > MAX_UPSTREAM_BYTES:
            return (
                "upstream_bad_reply",
                (
                    f"ответ продавца больше предела {MAX_UPSTREAM_BYTES} байт "
                    f"(получено {size})"
                ),
            )
        if not reply.text.strip() and not reply.structured and not parts:
            return "upstream_bad_reply", "ответ продавца пуст"
        return None

    @staticmethod
    def _deliver(reply: CallOutcome) -> CallOutcome:
        return CallOutcome(reply.text, False, reply.structured, list(reply.parts or []))

    def _reverse(self, account_id: int, entry_id: int) -> bool:
        """Идемпотентная отмена. False: отменить не удалось, запись осталась открытой."""
        try:
            self._ledger.reverse(entry_id)
        except Exception as exc:  # noqa: BLE001
            self._unreversed.add(entry_id)
            self._event(
                "reverse_failed",
                f"не удалось отменить списание {entry_id}: {type(exc).__name__}",
                account_id,
            )
            self._notify_owner(
                "reverse_failed",
                "Не удалось отменить списание после сбоя продавца; запись "
                "останется открытой и откатится при перезапуске шлюза.",
            )
            return False
        self._unreversed.discard(entry_id)
        return True

    async def drain(self, timeout: float = UPSTREAM_TIMEOUT_S + 5) -> None:
        """При остановке: дождаться начатых вызовов продавца, затем закрывать базу."""
        if self._flights:
            await asyncio.wait(set(self._flights), timeout=timeout)

    def retry_reversals(self) -> int:
        """Повтор отмен, которые не удались сразу. Возвращает число отменённых.

        Трогает только записи, отмену которых этот процесс уже пробовал: открытое
        списание идущего вызова чужим не считается.
        """
        done = 0
        for entry_id in sorted(self._unreversed):
            try:
                self._ledger.reverse(entry_id)
            except Exception:  # noqa: BLE001 - попробуем ещё раз через 5 секунд
                _log.warning("повтор отмены списания %s не удался", entry_id)
            else:
                self._unreversed.discard(entry_id)
                done += 1
        return done

    # --- слоты продавца ------------------------------------------------------

    def _acquire(self, account_id: int, source: str | None) -> tuple | None:
        """Слот вызова продавца или None («занято»). Освобождает _release."""
        if self._slots_total >= MAX_CONCURRENT_UPSTREAM:
            return None
        if self._slots_account.get(account_id, 0) >= MAX_CONCURRENT_PER_ACCOUNT:
            return None
        free_key = None
        if not self._ledger.has_credit(account_id):
            free_key = address_key(source)
            limit = (
                MAX_CONCURRENT_FREE_PER_ADDRESS
                if self._free_per_address is None
                else self._free_per_address
            )
            if (
                self._slots_free_total >= MAX_CONCURRENT_FREE_TOTAL
                or self._slots_free_address.get(free_key, 0) >= limit
            ):
                return None
            self._slots_free_total += 1
            self._slots_free_address[free_key] = (
                self._slots_free_address.get(free_key, 0) + 1
            )
        self._slots_total += 1
        self._slots_account[account_id] = self._slots_account.get(account_id, 0) + 1
        return (account_id, free_key)

    def _release(self, slot: tuple) -> None:
        account_id, free_key = slot
        self._slots_total -= 1
        left = self._slots_account.get(account_id, 0) - 1
        if left > 0:
            self._slots_account[account_id] = left
        else:
            self._slots_account.pop(account_id, None)
        if free_key is not None:
            self._slots_free_total -= 1
            left = self._slots_free_address.get(free_key, 0) - 1
            if left > 0:
                self._slots_free_address[free_key] = left
            else:
                self._slots_free_address.pop(free_key, None)

    @staticmethod
    def _busy(name: str) -> CallOutcome:
        return _error(f"продавец занят, повторите вызов {name}")

    def _refusal(self, reversed_ok: bool, name: str, reason: str) -> CallOutcome:
        if reversed_ok:
            return _error(f"{reason}; списание отменено, повторите вызов {name}")
        return _error(
            f"{reason}; списание не удалось отменить сразу, владелец уведомлён: "
            "деньги вернутся автоматически"
        )

    async def _execute(
        self,
        account_id: int,
        name: str,
        arguments: dict,
        price: int,
        entry_id: int,
    ) -> CallOutcome:
        """Фоновая задача: сама ставит исход списания, что бы ни делал покупатель."""
        try:
            async with asyncio.timeout(self._timeout):
                reply = await self._upstream.call(name, arguments)
            problem = self._check_reply(reply)
            if problem is not None:
                kind, text = problem
                ok = self._reverse(account_id, entry_id)
                self._event(kind, f"{name}: {text}", account_id)
                return self._refusal(ok, name, text)
            try:
                closed = self._ledger.close_charge(entry_id)
            except Exception as exc:  # noqa: BLE001
                ok = self._reverse(account_id, entry_id)
                self._event(
                    "close_failed",
                    f"{name}: не удалось зафиксировать списание: {type(exc).__name__}",
                    account_id,
                )
                return self._refusal(ok, name, "не удалось зафиксировать списание")
            if not closed:
                return _error(f"списание отменено, повторите вызов {name}")
            self._needed.pop(account_id, None)
            out = self._deliver(reply)
            receipt = await self._receipt(
                account_id, name, arguments, price, entry_id, out
            )
            if receipt is not None:
                out.meta = {META_KEY: receipt}
            return out
        except asyncio.CancelledError:
            self._reverse(account_id, entry_id)
            raise
        except Exception as exc:  # noqa: BLE001
            kind, text = self._classify(exc)
            ok = self._reverse(account_id, entry_id)
            self._event(kind, f"{name}: {text}", account_id)
            return self._refusal(ok, name, "продавец не вернул результат")

    async def _receipt(
        self,
        account_id: int,
        name: str,
        arguments: dict,
        price: int,
        entry_id: int,
        out: CallOutcome,
    ) -> dict | None:
        """Квитанция закрытого списания. Её сбой результат покупателя не отнимает:
        деньги уже списаны, и отказ здесь означал бы оплату без результата.

        Подпись идёт в отдельном потоке: ГОСТ на чистом Python считает десятки
        миллисекунд, и в цикле событий на это время замерли бы все покупатели.
        """
        signer = self._receipts
        if signer is None:
            return None
        try:
            fixed = {
                "v": 1,
                "type": "rubl402.receipt",
                "gateway": self._ledger.gateway_tag(),
                "entry": entry_id,
                "account": account_id,
                "tool": name,
                "amount_kopecks": price,
                "currency": "RUB",
                # боевой запуск, но зачислен платёж тестового магазина ЮKassa:
                # часть денег на счетах ненастоящая, и пометка обязана это сказать
                "livemode": self._livemode and not self._ledger.saw_test_payment(),
                "issued_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "arguments_sha256": digest(arguments),
                "result_sha256": digest(
                    {"text": out.text, "structured": out.structured, "parts": out.parts}
                ),
            }

            def build(seq: int, prev: str) -> dict:
                return signer.sign({**fixed, "seq": seq, "prev": prev})

            async with self._receipt_turn:
                return await asyncio.to_thread(
                    self._ledger.add_receipt, entry_id, build
                )
        except Exception as exc:  # noqa: BLE001
            self._event(
                "receipt_failed",
                f"{name}: квитанция не выдана: {type(exc).__name__}",
                account_id,
            )
            return None

    # --- «нужна оплата» ------------------------------------------------------

    async def _settle(self, account_id: int, source: str | None) -> str:
        try:
            return await self._cashier.settle_pending(account_id, source=source)
        except YooKassaUnavailable:
            self._event(
                "yookassa_down",
                "ЮKassa недоступна при сверке ожидающего платежа",
                account_id,
            )
        except Exception as exc:  # noqa: BLE001 - отмена (BaseException) не глотается
            self._cashier_failed("settle_pending", exc, account_id)
        return "unavailable"

    def _cashier_failed(self, method: str, exc: BaseException, account_id: int) -> bool:
        text = f"Кассир: {method} упал: {type(exc).__name__}"
        self._event("cashier_error", text, account_id)
        return self._notify_owner("cashier_error", text)

    def _payment_required(
        self, account_id: int, name: str, price: int, status: str
    ) -> CallOutcome:
        self._remember_needed(account_id, price)
        pending = self._ledger.pending_payment(account_id)
        url = pending.url if pending is not None else None
        body: dict = {
            "error": "payment_required",
            "code": 402,
            "price_kopecks": price,
            "balance_kopecks": self._ledger.balance(account_id),
        }
        if url:
            body["payment_url"] = url
        if status == "unavailable":
            body["topup_available"] = False
        if status == "checking":
            step = (
                f"Оплата проверяется, повторно не платите; "
                f"повтори вызов {name} через 10 секунд"
            )
        elif url:
            step = (
                f"Покажи пользователю payment_url. После оплаты повтори вызов {name}."
            )
        elif status == "unavailable":
            step = f"Пополнение временно недоступно. Повтори вызов {name} позже"
        else:
            step = (
                "Вызови r402_topup и покажи пользователю ссылку на оплату. "
                f"После оплаты повтори вызов {name}."
            )
        body["next_step"] = step
        return CallOutcome(json.dumps(body, ensure_ascii=False), True, body)

    # --- свои инструменты ----------------------------------------------------

    async def _service(
        self, account_id: int, name: str, arguments: dict, source: str | None
    ) -> CallOutcome:
        if name == "r402_balance":
            balance = self._ledger.balance(account_id)
            return CallOutcome(
                f"Баланс: {rub_text(balance)}", False, {"balance_kopecks": balance}
            )
        arg = "request" if name == "r402_topup" else "message"
        value = arguments.get(arg) if isinstance(arguments, dict) else None
        if not isinstance(value, str) or not value.strip():
            return _error(f"нужен текстовый аргумент {arg}")
        method = "topup" if name == "r402_topup" else "support"
        try:
            if method == "topup":
                email = None
                if self._payer_email:
                    email = check_email(arguments.get("email"))
                    if email is None:
                        return _error(_NEED_EMAIL)
                with payer(email):
                    return await self._topup(account_id, value, source)
            reply = await self._cashier.support(account_id, value, source=source)
            return CallOutcome(reply, False)
        except YooKassaUnavailable:
            self._event("yookassa_down", f"ЮKassa недоступна в {method}", account_id)
            return _error(_YK_DOWN)
        except TopupUnavailable:
            return _error(_TOPUP_LIMIT)
        except GuardError as exc:
            return _error(str(exc))
        except Exception as exc:  # noqa: BLE001 - отмена (BaseException) не глотается
            queued = self._cashier_failed(method, exc, account_id)
            if queued:
                return _error(_CASHIER_FAILED[method])
            return _error(_CASHIER_FAILED[method].split(":")[0] + ": повторите позже")

    async def _topup(
        self, account_id: int, request: str, source: str | None
    ) -> CallOutcome:
        result = await self._cashier.topup(
            account_id, request, source=source, needed=self._needed.get(account_id, 0)
        )
        if result.credited:
            balance = self._ledger.balance(account_id)
            return CallOutcome(
                f"Платёж зачислен, баланс {rub_text(balance)}. Платить не нужно: "
                "повторите вызов платного инструмента, который вернул «нужна оплата»; "
                "r402_topup снова не вызывайте",
                False,
                {"credited": True, "balance_kopecks": balance},
            )
        if not result.url:
            return _error(_YK_DOWN)
        return CallOutcome(
            f"{result.message} Ссылка на оплату: {result.url}",
            False,
            {
                "payment_id": result.payment_id,
                "payment_url": result.url,
                "amount_kopecks": result.amount,
            },
        )
