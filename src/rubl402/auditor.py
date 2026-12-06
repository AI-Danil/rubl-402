"""Сверка Журнала с тестовым магазином и отчёты владельцу."""

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from rubl402.cashier import CREATING_TTL, own_prefix
from rubl402.ledger import Ledger, Payment, split_notice
from rubl402.llm import LLM, ToolSpec
from rubl402.money import rub_text
from rubl402.notify import Notifier, deliver_outbox
from rubl402.prices import PriceList
from rubl402.settlement import check_row
from rubl402.textsafe import clean_model_text
from rubl402.yookassa import (
    YooKassa,
    YooKassaBadReply,
    YooKassaForbidden,
    YooKassaUnavailable,
)

BATCH = 50
MAX_UNAVAILABLE_STREAK = 3
MIN_WINDOW = timedelta(hours=24)
MARK_OVERLAP = timedelta(hours=1)
MAX_WINDOW = timedelta(days=7)
REFUND_MAX_ATTEMPTS = 20
DAY = timedelta(days=1)


def utcnow():
    return datetime.now(UTC)


@dataclass
class ReconcileReport:
    credited: list[str] = field(default_factory=list)
    refunded: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    debts: dict[int, int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    accounts: set[int] = field(default_factory=set)
    failed: bool = False
    _answered: bool = False
    _offline: bool = False

    def unavailable(self) -> bool:
        return self._offline and not self._answered

    def empty(self) -> bool:
        return not (
            self.credited
            or self.refunded
            or self.unknown
            or self.problems
            or self.debts
        )

    def error(self, exc):
        self.failed = True
        if isinstance(exc, YooKassaUnavailable):
            self._offline = True
        else:
            self._answered = True


@dataclass
class _Checks:
    checked: dict[int, bool] = field(default_factory=dict)
    invoices_complete: bool | None = None


class Auditor:
    def __init__(
        self,
        llm: LLM | None,
        yk: YooKassa,
        ledger: Ledger,
        prices: PriceList,
        notifier: Notifier | None,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.llm, self.yk, self.ledger = llm, yk, ledger
        self.prices, self.notifier, self.now = prices, notifier, now
        self._prefix = own_prefix(ledger.gateway_tag())
        self._failed_runs = 0
        self._run_lock = asyncio.Lock()

    def _window(self, name, now):
        mark = self.ledger.get_mark(name) or now
        since = min(mark - MARK_OVERLAP, now - MIN_WINDOW)
        return since, min(now, since + MAX_WINDOW)

    async def _read_window(self, kind, since, until):
        if kind == "payments":
            data = await self.yk.get_payments_list(
                since, status="succeeded", until=until
            )
        else:
            data = await self.yk.get_refunds_list(since, until=until)
        return data, self.yk.last_skipped

    async def _list_for_audit(self, kind, now, report):
        since, until = self._window(kind, now)
        retry_kind = kind + "_scan"
        pending = self.ledger.deferred(retry_kind, 1)
        try:
            data, skipped = await self._read_window(kind, since, until)
        except YooKassaForbidden as exc:
            if kind != "refunds":
                report.error(exc)
            else:
                report._answered = True
                self._once(
                    report,
                    "refunds_forbidden",
                    now.date().isoformat(),
                    "Возвраты недоступны в этом магазине: ЮKassa отклонила запрос списка.",
                )
            return [], None, None
        except Exception as exc:  # noqa: BLE001 - локальная очередь должна продолжать работать
            report.error(exc)
            return [], None, None
        report._answered = True
        if skipped:
            label = "платежей" if kind == "payments" else "возврата"
            self._once(
                report,
                kind + "_skipped",
                now.date().isoformat(),
                f"Записей списка {label} не разобрано: {skipped}. Запланирована повторная проверка.",
            )
            report.failed = True
            # У повреждённой записи может отсутствовать даже ID или дата.
            # Повторяем календарные сутки, не блокируя общий курсор.
            day = since.astimezone(UTC).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            while day <= until:
                self.ledger.defer(retry_kind, day.isoformat())
                day += DAY
        resolved = None
        if pending and (
            pending[0]["last_try"] is None or pending[0]["last_try"] <= now - DAY
        ):
            key = pending[0]["key"]
            day = datetime.fromisoformat(key)
            try:
                retried, remaining = await self._read_window(
                    kind, day, min(day + DAY, now)
                )
            except Exception as exc:  # noqa: BLE001 - основной курсор независим от повтора
                self.ledger.touch_deferred(retry_kind, key, False)
                report.error(exc)
            else:
                data = list({p.id: p for p in [*data, *retried]}.values())
                if remaining:
                    self.ledger.touch_deferred(retry_kind, key, False)
                    report.failed = True
                    self._once(
                        report,
                        kind + "_retry_partial",
                        f"{key}:{now.date()}",
                        f"Повтор списка за {day.date()}: не разобрано {remaining} записей. Следующая попытка через сутки.",
                    )
                else:
                    resolved = key
        return data, until, resolved

    def _finish_list(self, kind, until, resolved):
        if until is not None:
            self.ledger.set_mark(kind, until)
        if resolved is not None:
            self.ledger.resolve_deferred(kind + "_scan", resolved)

    def _once(self, report, kind, key, message):
        if self.ledger.note_once(kind, key):
            report.problems.append(message)

    async def _check(self, row: Payment, report, checks):
        if row.row_id in checks.checked:
            return False
        if (
            row.check_failures >= REFUND_MAX_ATTEMPTS
            and row.last_checked
            and row.last_checked > self.now() - DAY
        ):
            checks.checked[row.row_id] = False
            return False
        try:
            status = await check_row(self.ledger, self.yk, row, alarm=False)
        except Exception as exc:  # noqa: BLE001 - сбой строки не прерывает очередь
            checks.checked[row.row_id] = False
            if row.check_failures + 1 >= REFUND_MAX_ATTEMPTS:
                self._once(
                    report,
                    "audit_stuck",
                    str(row.row_id),
                    f"Платёж {row.payment_id}: многократный сбой, повтор проверки через сутки.",
                )
                return False
            report.error(exc)
            return isinstance(exc, YooKassaUnavailable)
        checks.checked[row.row_id] = status != "invalid"
        report._answered = True
        if status == "credited":
            report.credited.append(row.payment_id)
            report.accounts.add(row.account_id)
            if row.status == "failed" or row.created_at < self.now() - MAX_WINDOW:
                self.ledger.add_event(
                    "late_payment_credited",
                    f"Позднее зачисление {row.payment_id}",
                    row.account_id,
                )
        elif status == "invalid":
            self._once(
                report,
                "audit_invalid",
                str(row.row_id),
                f"Платёж {row.payment_id}: данные не совпали, решает владелец.",
            )
        return False

    async def _check_queue(self, rows, report, checks):
        streak = 0
        for row in rows:
            if row.row_id in checks.checked:
                continue
            offline = await self._check(row, report, checks)
            streak = streak + 1 if offline else 0
            if streak >= MAX_UNAVAILABLE_STREAK:
                break

    async def _check_invoices(self, report, checks):
        if checks.invoices_complete is None:
            rows = self.ledger.unlinked_invoices()
            await self._check_queue(rows, report, checks)
            checks.invoices_complete = all(
                checks.checked.get(row.row_id) for row in rows
            )
        return checks.invoices_complete

    async def _payments(self, report, checks, now):
        listed, until, resolved = await self._list_for_audit("payments", now, report)
        known, unknown = [], []
        for payment in listed:
            row = self.ledger.payment(payment.id)
            if row is None:
                unknown.append(payment)
            elif not row.credited:
                known.append(row)
        await self._check_queue(known, report, checks)
        await self._check_queue(
            self.ledger.payments_to_check(BATCH, now), report, checks
        )
        if unknown and await self._check_invoices(report, checks):
            for payment in unknown:
                if self.ledger.payment(
                    payment.id
                ) is not None or not payment.description.startswith(self._prefix):
                    continue
                if self.ledger.note_once("audit_orphan", payment.id):
                    report.unknown.append(payment.id)
                    match = re.search(r"пополнение #(\d{1,15})", payment.description)
                    row = self.ledger.payment_by_row(int(match[1])) if match else None
                    if row:
                        report.problems.append(
                            f"Сирота {payment.id}, строка {row.row_id}, счёт {row.account_id}. Нужна проверка."
                        )
        self._finish_list("payments", until, resolved)

    async def _refund_one(self, item, report, checks):
        rid, pid = item["key"], item["data"]
        info = await self.yk.get_refund(rid)
        report._answered = True
        if info.id != rid or info.payment_id != pid:
            report.problems.append(
                f"Возврат {rid}: ответ относится к другому платежу или возврату."
            )
            return True
        if info.status == "canceled":
            return True
        row = self.ledger.payment(pid)
        if row is None:
            complete = await self._check_invoices(report, checks)
            row = self.ledger.payment(pid)
            if row is None and not complete:
                return False
        if row is None:
            payment = await self.yk.get_payment(pid)
            if payment.id != pid:
                raise YooKassaBadReply("Не совпал идентификатор платежа")
            if not payment.description.startswith(self._prefix):
                return True
        if row is None or not row.credited or info.status != "succeeded":
            self._once(
                report,
                "audit_waiting",
                rid,
                f"Возврат {rid} ждёт зачисления или завершения.",
            )
            return False
        outcome = self.ledger.apply_refund(rid, pid, info.amount)
        if outcome.status == "applied":
            report.refunded.append(rid)
            report.accounts.add(row.account_id)
        elif outcome.status == "rejected":
            report.problems.append(
                f"Возврат {rid} превышает зачисление, решает владелец."
            )
        return True

    async def _refunds(self, report, checks, now):
        listed, until, resolved = await self._list_for_audit("refunds", now, report)
        for info in listed:
            self.ledger.list_refund(info.id, info.payment_id)
        self._finish_list("refunds", until, resolved)
        streak = 0
        for item in self.ledger.refunds_to_check(BATCH, now, REFUND_MAX_ATTEMPTS):
            rid = item["key"]
            try:
                done = await self._refund_one(item, report, checks)
            except Exception as exc:  # noqa: BLE001 - ошибка одной записи изолирована
                count = self.ledger.touch_deferred("refund", rid, False)
                report.error(exc)
                if count >= REFUND_MAX_ATTEMPTS:
                    self._once(
                        report,
                        "refund_stuck",
                        rid,
                        f"Возврат {rid}: {count} сбоев проверки. Повтор через сутки.",
                    )
                streak = streak + 1 if isinstance(exc, YooKassaUnavailable) else 0
                if streak >= MAX_UNAVAILABLE_STREAK:
                    break
            else:
                streak = 0
                if done:
                    self.ledger.resolve_deferred("refund", rid)
                else:
                    self.ledger.touch_deferred("refund", rid)

    async def _reconcile(self, report):
        checks, now = _Checks(), self.now()
        await self._payments(report, checks, now)
        await self._refunds(report, checks, now)
        if report.accounts:
            report.debts = {
                a["id"]: a["debt"]
                for a in self.ledger.accounts()
                if a["debt"] and a["id"] in report.accounts
            }

    async def reconcile(self) -> ReconcileReport:
        report = ReconcileReport()
        await self._reconcile(report)
        return report

    def _enqueue(self, message):
        for part in split_notice(message):
            self.ledger.enqueue_notice(part)

    async def _deliver(self):
        if self.notifier is not None:
            await deliver_outbox(self.ledger, self.notifier)

    def _health(self, report):
        now = self.now()
        if report.unavailable():
            start = self.ledger.get_mark("yk_down_since")
            if start is None:
                self.ledger.set_mark("yk_down_since", now)
            elif now - start >= timedelta(minutes=30):
                self._once(
                    report,
                    "yk_outage",
                    start.isoformat(),
                    "ЮKassa недоступна 30 минут: проверьте токен.",
                )
            self._failed_runs = 0
            return
        self.ledger.clear_mark("yk_down_since")
        self._failed_runs = self._failed_runs + 1 if report.failed else 0
        if self._failed_runs == 3:
            report.problems.append(
                "Предупреждение: сверка не проходит 3 запуска подряд."
            )

    async def _summarize(self, report, *, daily=False):
        labels = {
            f"С{i}": account for i, account in enumerate(sorted(report.accounts), 1)
        }
        safe = (
            f"Зачисления: {', '.join(f'П{i + 1}' for i in range(len(report.credited))) or 'нет'}. "
            f"Возвраты: {', '.join(f'В{i + 1}' for i in range(len(report.refunded))) or 'нет'}. "
            f"Счета: {', '.join(labels) or 'нет'}. Без связи: {len(report.unknown)}. "
            f"Замечаний: {len(report.problems)}. Долгов: {len(report.debts)}."
        )
        if daily:
            safe += (
                f" Выручка за сутки: {rub_text(self.ledger.revenue(self.now() - DAY))}."
            )
        approvals = 0
        granted = set()
        message = ""

        async def get_report(args):
            return safe

        async def notify_owner(args):
            nonlocal message
            if not message and isinstance(args.get("text"), str):
                message = clean_model_text(args["text"], 500)
            return "Принято"

        async def grant(args):
            nonlocal approvals
            account, amount, reason = (
                labels.get(args.get("account_label")),
                args.get("amount"),
                args.get("reason"),
            )
            if (
                account is None
                or account in granted
                or type(amount) is not int
                or not 0 < amount <= 2**31 - 1
                or not isinstance(reason, str)
            ):
                return "Отклонено"
            reason = clean_model_text(reason, 200)
            threshold = self.prices.compensation_threshold
            if self.ledger.compensate_within_limits(
                account,
                amount,
                reason,
                since=self.now() - DAY,
                per_account=threshold,
                total=threshold,
            ):
                granted.add(account)
                return "Компенсация применена"
            if approvals >= 3:
                return "Достигнут предел согласований"
            payload = {"account_id": account, "amount": amount, "reason": reason}
            self.ledger.create_approval(
                "compensation",
                payload,
                notice=f"Согласовать {rub_text(amount)} на счёт {account}? {reason}",
            )
            approvals += 1
            granted.add(account)
            return "Ожидает согласования"

        def tool(name, description, types, handler):
            schema = {
                "type": "object",
                "properties": {key: {"type": typ} for key, typ in types.items()},
                "required": list(types),
                "additionalProperties": False,
            }
            return ToolSpec(name, description, schema, handler)

        tools = [
            tool("get_report", "Краткие итоги проверки", {}, get_report),
            tool(
                "notify_owner",
                "Предложить резюме владельцу",
                {"text": "string"},
                notify_owner,
            ),
        ]
        if not daily:
            tools.append(
                tool(
                    "grant_compensation",
                    "Компенсация в копейках при подтверждённой необходимости",
                    {
                        "account_label": "string",
                        "amount": "integer",
                        "reason": "string",
                    },
                    grant,
                )
            )
        if self.llm is not None:
            try:
                await self.llm.run(
                    "Ты Ревизор. Получи отчёт и сообщи итоги владельцу по-русски. "
                    "Компенсации возможны только при обоснованном ущербе.",
                    safe,
                    tools,
                )
            except Exception:  # noqa: BLE001 - итоговые факты владельцу отправит код
                self.ledger.add_event("auditor_llm_down", "Резюме составлено кодом")
        return message

    def _owner_text(self, report, message, title):
        lines = [title]
        if message:
            lines.append(message)
        for name, items in (
            ("Зачислены", report.credited),
            ("Возвраты", report.refunded),
            ("Без записи", report.unknown),
        ):
            if items:
                lines.append(f"{name}: {', '.join(items)}")
        lines.extend(report.problems)
        lines.extend(f"Долг, счёт {a}: {rub_text(d)}" for a, d in report.debts.items())
        return "\n".join(lines)

    async def run_once(self) -> str:
        async with self._run_lock:
            await self._deliver()
            self.ledger.flag_stale_creating(self.now() - CREATING_TTL)
            report = ReconcileReport()
            message = ""
            try:
                await self._reconcile(report)
                self._health(report)
                if not report.empty():
                    message = await self._summarize(report)
            finally:
                if not report.empty():
                    self._enqueue(self._owner_text(report, message, "Сверка платежей"))
                await self._deliver()
            if report.unavailable():
                return "unavailable"
            if report.failed:
                return "failed"
            return "quiet" if report.empty() else "reported"

    def daily_due(self) -> bool:
        mark = self.ledger.get_mark("daily_report")
        return mark is None or self.now() - mark >= DAY

    async def daily_report(self) -> str:
        async with self._run_lock:
            if not self.daily_due():
                return "quiet"
            now = self.now()
            report = ReconcileReport()
            report.debts = {
                a["id"]: a["debt"] for a in self.ledger.accounts() if a["debt"]
            }
            message = await self._summarize(report, daily=True)
            title = (
                f"Суточный отчёт. Выручка: {rub_text(self.ledger.revenue(now - DAY))}."
            )
            self._enqueue(self._owner_text(report, message, title))
            self.ledger.set_mark("daily_report", now)
            self.ledger.purge_old()
            await self._deliver()
            return "reported"
