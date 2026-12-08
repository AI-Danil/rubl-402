import re
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from helpers import hour_ago, register_payment, run_in_two_threads, try_charge

from rubl402.ledger import (
    MAX_TEXT,
    EventThrottle,
    InsufficientFunds,
    Ledger,
    PaymentInProgress,
    RefundOutcome,
    split_notice,
)
from rubl402.receipts import body_hash


def funded(ledger, acc, amount=10000, pid="p1"):
    register_payment(ledger, acc, pid, amount, "u-" + pid)
    assert ledger.credit_payment(pid, amount) is True


def test_charge_and_reverse(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "https://pay/p1")
    assert ledger.credit_payment("p1", 10000) is True
    entry = ledger.charge(acc, 500, "search")
    assert ledger.balance(acc) == 9500
    ledger.reverse(entry)
    assert ledger.balance(acc) == 10000


def test_payment_credited_once(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "u")
    assert ledger.credit_payment("p1", 10000) is True
    assert ledger.credit_payment("p1", 10000) is False
    assert ledger.balance(acc) == 10000


def test_charge_without_funds(ledger, acc):
    with pytest.raises(InsufficientFunds):
        ledger.charge(acc, 500, "search")
    assert ledger.balance(acc) == 0


def test_refund_larger_than_balance_records_debt(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "u")
    ledger.credit_payment("p1", 10000)
    ledger.charge(acc, 9000, "search")
    assert ledger.apply_refund("r1", "p1", 10000) == RefundOutcome("applied", 9000, "")
    assert ledger.balance(acc) == 0
    assert ledger.apply_refund("r1", "p1", 10000).status == "duplicate"
    assert ledger.balance(acc) == 0


def test_concurrent_charges_allow_only_one(tmp_path):
    path = str(tmp_path / "l.db")
    a = Ledger(path)
    acc = a.create_account("h")
    register_payment(a, acc, "p1", 500, "u")
    a.credit_payment("p1", 500)
    ledgers = [Ledger(path), Ledger(path)]
    try:
        results = run_in_two_threads(lambda i: try_charge(ledgers[i], acc, 500))
        assert sorted(results) == ["insufficient", "ok"]
        assert a.balance(acc) == 0
    finally:
        for led in [a, *ledgers]:
            led.close()


@pytest.mark.parametrize("amount", [0, -500, 5.0, "500", True])
def test_amount_must_be_positive_int(ledger, acc, amount):
    with pytest.raises(ValueError):
        ledger.charge(acc, amount, "search")
    with pytest.raises(ValueError):
        ledger.reserve_payment(acc, amount)
    with pytest.raises(ValueError):
        ledger.credit_payment("p1", amount)
    with pytest.raises(ValueError):
        ledger.apply_refund("r1", "p1", amount)
    with pytest.raises(ValueError):
        ledger.compensate_within_limits(
            acc, amount, "x", since=hour_ago(), per_account=10**6, total=10**6
        )


def test_canceled_payment_is_not_credited(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "u")
    ledger.mark_payment("p1", "canceled")
    assert ledger.credit_payment("p1", 10000) is False and ledger.balance(acc) == 0


def test_credit_with_other_amount_is_refused(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "u")
    with pytest.raises(ValueError):
        ledger.credit_payment("p1", 20000)
    assert ledger.balance(acc) == 0 and ledger.payment("p1").credited is False


def test_credit_unknown_payment(ledger, acc):
    assert ledger.credit_payment("nope", 100) is False


def test_refund_of_uncredited_payment_is_rejected(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "u")
    out = ledger.apply_refund("r1", "p1", 10000)
    assert out.status == "rejected" and out.reason == "not_credited"
    assert ledger.refund_known("r1") is False
    assert ledger.apply_refund("r2", "unknown", 100).status == "rejected"


def test_refunds_cannot_exceed_credited(ledger, acc):
    funded(ledger, acc)
    assert ledger.apply_refund("r1", "p1", 6000).status == "applied"
    out = ledger.apply_refund("r2", "p1", 6000)
    assert out.status == "rejected" and out.reason == "over_credited"
    assert ledger.balance(acc) == 4000
    assert ledger.apply_refund("r3", "p1", 4000).status == "applied"
    assert ledger.balance(acc) == 0


def test_refund_takes_only_what_is_there(ledger, acc):
    funded(ledger, acc)
    assert ledger.apply_refund("r1", "p1", 3000) == RefundOutcome("applied", 0, "")
    assert ledger.balance(acc) == 7000


def test_reverse_pays_refund_debt_first(ledger, acc):
    funded(ledger, acc)
    entry = ledger.charge(acc, 10000, "search")
    assert ledger.apply_refund("r1", "p1", 10000).debt == 10000
    ledger.reverse(entry)
    assert ledger.balance(acc) == 0 and ledger.accounts()[0]["debt"] == 0
    assert any(e["kind"] == "debt_repaid" for e in ledger.events())


def test_reverse_after_topup_repaid_debt_returns_full(ledger, acc):
    funded(ledger, acc)
    entry = ledger.charge(acc, 10000, "search")
    assert ledger.apply_refund("r1", "p1", 10000).debt == 10000
    funded(ledger, acc, 30000, "p2")
    assert ledger.balance(acc) == 20000
    ledger.reverse(entry)
    assert ledger.balance(acc) == 30000 and ledger.accounts()[0]["debt"] == 0


def test_reverse_does_not_touch_old_debt(ledger, acc):
    funded(ledger, acc)
    ledger.close_charge(ledger.charge(acc, 10000, "search"))
    assert ledger.apply_refund("r1", "p1", 10000).debt == 10000  # старый долг
    funded(ledger, acc, 500, "p2")  # пополнение гасит часть
    assert ledger.accounts()[0]["debt"] == 9500
    funded_amount_before = ledger.balance(acc)
    # пополнение больше нуля, но долг остаётся; новый вызов и его отмена долг не трогают
    register_payment(ledger, acc, "p3", 100, "u3")
    ledger.credit_payment("p3", 100)
    assert ledger.accounts()[0]["debt"] == 9400
    assert ledger.balance(acc) == funded_amount_before == 0
    # долг больше пополнений: баланс 0, списывать нечем


def test_reverse_old_debt_untouched_by_later_charge_reverse(ledger, acc):
    funded(ledger, acc)
    ledger.close_charge(ledger.charge(acc, 10000, "search"))
    ledger.apply_refund("r1", "p1", 10000)  # долг 10000, возврат был до
    ledger.compensate_within_limits(
        acc, 700, "c", since=hour_ago(), per_account=10**6, total=10**6
    )
    entry = ledger.charge(acc, 500, "search")  # списание позже возврата
    ledger.reverse(entry)
    assert ledger.balance(acc) == 700 and ledger.accounts()[0]["debt"] == 10000


def test_one_open_payment_per_account_in_database(ledger, acc):
    ledger.reserve_payment(acc, 30000)
    with pytest.raises(PaymentInProgress):
        ledger.reserve_payment(acc, 30000)


def test_open_payment_index_is_in_the_schema(ledger, acc):
    ledger.reserve_payment(acc, 100)
    with pytest.raises(sqlite3.IntegrityError):
        ledger._db.execute(
            "INSERT INTO payments(account_id, amount, status, created_at) VALUES (?,?,?,?)",
            (acc, 100, "pending", "2026-01-01T00:00:00+00:00"),
        )


def test_open_charge_is_recovered(ledger, acc):
    funded(ledger, acc)
    ledger.charge(acc, 500, "search")
    done = ledger.charge(acc, 500, "search")
    assert ledger.close_charge(done) is True
    assert ledger.recover_open_charges() == 1 and ledger.balance(acc) == 9500
    assert ledger.recover_open_charges() == 0


def test_close_charge_on_reversed_entry_returns_false(ledger, acc):
    funded(ledger, acc)
    entry = ledger.charge(acc, 500, "search")
    ledger.reverse(entry)
    assert ledger.close_charge(entry) is False and ledger.balance(acc) == 10000
    assert ledger.close_charge(99999) is False


def test_reverse_is_idempotent_and_ignores_unknown_and_closed(ledger, acc):
    funded(ledger, acc)
    entry = ledger.charge(acc, 500, "search")
    ledger.reverse(entry)
    ledger.reverse(entry)
    ledger.reverse(424242)
    assert ledger.balance(acc) == 10000
    done = ledger.charge(acc, 500, "search")
    ledger.close_charge(done)
    ledger.reverse(done)  # услуга оказана: деньги не возвращаются
    assert ledger.balance(acc) == 9500


def test_next_topup_repays_refund_debt(ledger, acc):
    funded(ledger, acc)
    ledger.close_charge(ledger.charge(acc, 10000, "search"))
    assert ledger.apply_refund("r1", "p1", 10000).debt == 10000
    funded(ledger, acc, 30000, "p2")
    assert ledger.balance(acc) == 20000 and ledger.accounts()[0]["debt"] == 0


def test_compensation_does_not_repay_debt(ledger, acc):
    funded(ledger, acc)
    ledger.close_charge(ledger.charge(acc, 10000, "search"))
    ledger.apply_refund("r1", "p1", 10000)
    assert ledger.compensate_within_limits(
        acc, 500, "c", since=hour_ago(), per_account=10**6, total=10**6
    )
    assert ledger.balance(acc) == 500 and ledger.accounts()[0]["debt"] == 10000


def test_gateway_tag_survives_restart(tmp_path):
    path = str(tmp_path / "l.db")
    a = Ledger(path)
    tag = a.gateway_tag()
    a.close()
    b = Ledger(path)
    assert b.gateway_tag() == tag and re.fullmatch(r"[a-z0-9]{8}", tag)
    b.close()


def test_fail_payment_closes_pending_but_keeps_it_reconcilable(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "https://pay/p1")
    row = ledger.payment("p1").row_id
    assert ledger.fail_payment(row) is True and ledger.fail_payment(row) is False
    assert ledger.open_payment(acc) is None
    assert ledger.payment("p1").url == "https://pay/p1"
    assert ledger.credit_payment("p1", 10000) is True


def test_fail_payment_refuses_credited(ledger, acc):
    funded(ledger, acc)
    assert ledger.fail_payment(ledger.payment("p1").row_id) is False


def test_attach_after_fail_remembers_id(ledger, acc):
    row = ledger.reserve_payment(acc, 10000)
    assert ledger.fail_payment(row) is True
    assert ledger.attach_payment(row, "late1", "u") is False
    assert ledger.payment("late1").status == "failed"
    assert ledger.credit_payment("late1", 10000) is True


def test_attach_twice_does_not_replace_id(ledger, acc):
    row = ledger.reserve_payment(acc, 10000)
    assert ledger.attach_payment(row, "a", "u") is True
    assert ledger.attach_payment(row, "b", "u") is False
    assert ledger.payment("b") is None


def test_payment_id_is_unique_across_both_columns(ledger, acc):
    register_payment(ledger, acc, "p1", 10000, "u")
    acc2 = ledger.create_account("h2")
    inv = ledger.reserve_payment(acc2, 10000, kind="invoice")
    ledger.attach_payment(inv, "inv1", "u2")
    assert ledger.link_invoice_payment(inv, "p1") is False
    assert ledger.link_invoice_payment(inv, "inv1") is False


def test_attach_refuses_id_already_paid_for_invoice(ledger, acc):
    inv = ledger.reserve_payment(acc, 10000, kind="invoice")
    ledger.attach_payment(inv, "inv1", "u")
    assert ledger.link_invoice_payment(inv, "pay9") is True
    ledger.mark_payment("inv1", "canceled")
    acc2 = ledger.create_account("h2")
    row = ledger.reserve_payment(acc2, 100)
    assert ledger.attach_payment(row, "pay9", "u") is False
    assert ledger.payment_by_row(row).payment_id is None


def test_invoice_paid_by_linked_payment_credits_once(ledger, acc):
    inv = ledger.reserve_payment(acc, 10000, kind="invoice")
    ledger.attach_payment(inv, "inv1", "u")
    assert [p.row_id for p in ledger.unlinked_invoices()] == [inv]
    assert ledger.link_invoice_payment(inv, "pay9") is True
    assert ledger.link_invoice_payment(inv, "pay10") is False
    assert ledger.unlinked_invoices() == []
    assert ledger.credit_payment("pay9", 10000) is True
    assert ledger.credit_payment("inv1", 10000) is False
    assert ledger.balance(acc) == 10000
    assert ledger.apply_refund("r1", "pay9", 1000).status == "applied"


def test_credit_index_one_topup_per_payment(ledger, acc):
    funded(ledger, acc)
    row = ledger.payment("p1").row_id
    with pytest.raises(sqlite3.IntegrityError):
        ledger._db.execute(
            "INSERT INTO entries(account_id, kind, amount, payment_row, created_at) VALUES (?,?,?,?,?)",
            (acc, "topup", 100, row, "2026-01-01T00:00:00+00:00"),
        )


@pytest.mark.parametrize(
    "kind,amount",
    [
        ("topup", -5),
        ("charge", 5),
        ("reversal", -5),
        ("refund", 5),
        ("compensation", -5),
        ("debt_repayment", 5),
    ],
)
def test_sign_by_kind_is_checked_by_database(ledger, acc, kind, amount):
    with pytest.raises(sqlite3.IntegrityError):
        ledger._db.execute(
            "INSERT INTO entries(account_id, kind, amount, payment_row, refund_id, charge_ref, created_at) "
            "VALUES (?,?,?,1,'x',1,'2026-01-01T00:00:00+00:00')",
            (acc, kind, amount),
        )


def test_entries_are_append_only(ledger, acc):
    funded(ledger, acc)
    with pytest.raises(sqlite3.DatabaseError):
        ledger._db.execute("UPDATE entries SET amount = 1")
    with pytest.raises(sqlite3.DatabaseError):
        ledger._db.execute("DELETE FROM entries")
    assert ledger.balance(acc) == 10000


def test_stale_creating_is_flagged(ledger, acc):
    ledger.reserve_payment(acc, 100)
    assert ledger.flag_stale_creating(datetime.now(UTC) - timedelta(hours=1)) == 0
    assert (
        ledger.flag_stale_creating(
            datetime.now(UTC) + timedelta(hours=1), account_id=acc + 1
        )
        == 0
    )
    assert (
        ledger.flag_stale_creating(
            datetime.now(UTC) + timedelta(hours=1), account_id=acc
        )
        == 1
    )
    assert ledger.open_payment(acc).status == "creating"
    assert ledger.flag_stale_creating(datetime.now(UTC) + timedelta(hours=1)) == 0
    assert len(ledger.unsent_notices()) == 1


def test_payments_to_check_order_and_age(ledger):
    now = datetime.now(UTC)
    accs = [ledger.create_account(f"h{i}") for i in range(4)]
    for i, a in enumerate(accs):
        register_payment(ledger, a, f"q{i}", 100, "u")
    rows = {f"q{i}": ledger.payment(f"q{i}").row_id for i in range(4)}
    ledger.touch_payment_check(rows["q0"], True)
    ledger.fail_payment(rows["q3"])
    ordered = [p.payment_id for p in ledger.payments_to_check(10, now)]
    assert ordered[-1] == "q0" and set(ordered) == {"q0", "q1", "q2", "q3"}
    assert len(ledger.payments_to_check(2, now)) == 2
    # старше семи суток и проверялось недавно — не берём; проверялось больше суток назад — берём
    later = now + timedelta(days=8)
    assert [
        p.payment_id
        for p in ledger.payments_to_check(10, later)
        if p.payment_id == "q0"
    ] == ["q0"]
    ledger.touch_payment_check(rows["q0"], True)
    assert "q0" in [
        p.payment_id for p in ledger.payments_to_check(10, later + timedelta(days=2))
    ]
    ledger.mark_payment("q1", "canceled")
    assert "q1" not in [p.payment_id for p in ledger.payments_to_check(10, now)]


def test_touch_payment_check_counts_failures(ledger, acc):
    register_payment(ledger, acc, "p1", 100, "u")
    row = ledger.payment("p1").row_id
    assert ledger.touch_payment_check(row, False) == 1
    assert ledger.touch_payment_check(row, False) == 2
    assert ledger.touch_payment_check(row, True) == 0


def test_mark_payment_rules(ledger, acc):
    register_payment(ledger, acc, "p1", 100, "u")
    with pytest.raises(ValueError):
        ledger.mark_payment("p1", "succeeded")
    assert ledger.mark_payment("p1", "canceled") is True
    assert ledger.mark_payment("p1", "canceled") is False
    funded(ledger, acc, 100, "p2")
    assert ledger.mark_payment("p2", "canceled") is False


def test_topups_last_24h_and_open_states(ledger, acc):
    register_payment(ledger, acc, "p1", 300, "u")
    assert ledger.topups_last_24h(acc) == 300
    ledger.fail_payment(ledger.payment("p1").row_id)
    assert ledger.topups_last_24h(acc) == 300
    ledger.mark_payment("p1", "canceled")
    assert ledger.topups_last_24h(acc) == 0
    row = ledger.reserve_payment(acc, 400)
    ledger.fail_payment(row)  # failed без идентификатора окончателен
    assert ledger.topups_last_24h(acc) == 0


def test_charged_since_ignores_reversed(ledger, acc):
    funded(ledger, acc)
    before = datetime.now(UTC) - timedelta(seconds=1)
    entry = ledger.charge(acc, 100, "t")
    assert ledger.charged_since(acc, before) is True
    ledger.reverse(entry)
    assert ledger.charged_since(acc, before) is False


def test_last_credited_and_has_credit(ledger, acc):
    assert ledger.has_credit(acc) is False and ledger.last_credited_payment(acc) is None
    funded(ledger, acc)
    funded(ledger, acc, 200, "p2")
    assert (
        ledger.has_credit(acc) is True
        and ledger.last_credited_payment(acc).payment_id == "p2"
    )


def test_account_lifecycle(ledger):
    a = ledger.create_account("kh")
    assert ledger.account_by_key_hash("kh") == a
    assert ledger.revoke_account(a) is True and ledger.account_by_key_hash("kh") is None
    assert ledger.revoke_account(999) is False
    assert ledger.account_revoked(a) is True


def test_compensation_limits(ledger, acc):
    since = hour_ago()
    acc2 = ledger.create_account("h2")
    kw = {"since": since, "per_account": 1000, "total": 1500}
    assert ledger.compensate_within_limits(acc, 600, "a", **kw) is True
    assert ledger.compensate_within_limits(acc, 600, "a", **kw) is False  # per_account
    assert ledger.compensate_within_limits(acc2, 950, "b", **kw) is False  # total
    assert ledger.compensate_within_limits(acc2, 500, "b", **kw) is True
    # одобренные согласованием компенсации в пределы не входят
    a = ledger.create_approval(
        "compensation", {"account_id": acc2, "amount": 9000, "reason": "r"}
    )
    ledger.apply_approval(a, True)
    assert ledger.compensate_within_limits(acc, 400, "c", **kw) is True


def test_approval_applies_once(ledger, acc):
    a = ledger.create_approval(
        "compensation", {"account_id": acc, "amount": 50000, "reason": "сбой"}
    )
    assert ledger.apply_approval(a, True).applied is True
    out = ledger.apply_approval(a, True)
    assert out.applied is False and out.approved is True
    assert ledger.apply_approval(a, False).approved is True  # прежнее решение
    assert ledger.balance(acc) == 50000


def test_approval_reject_and_unknown(ledger, acc):
    a = ledger.create_approval(
        "compensation", {"account_id": acc, "amount": 100, "reason": "r"}
    )
    assert ledger.approval(a)["status"] == "pending" and re.fullmatch(
        r"[a-z0-9]{8}", ledger.approval(a)["nonce"]
    )
    assert ledger.apply_approval(a, False).applied is True
    assert ledger.balance(acc) == 0
    assert ledger.apply_approval(a, True).applied is False
    out = ledger.apply_approval(777, True)
    assert out.applied is False and out.payload is None
    assert ledger.approval(777) is None


def test_approval_rejects_non_bool_and_bad_payload(ledger, acc):
    a = ledger.create_approval(
        "compensation", {"account_id": acc, "amount": 100, "reason": "r"}
    )
    with pytest.raises(ValueError):
        ledger.apply_approval(a, "yes")
    with pytest.raises(ValueError):
        ledger.create_approval(
            "compensation", {"account_id": acc, "amount": 0, "reason": "r"}
        )
    with pytest.raises(ValueError):
        ledger.create_approval("other", {})


def test_approval_on_revoked_account(ledger, acc):
    a = ledger.create_approval(
        "compensation", {"account_id": acc, "amount": 100, "reason": "r"}
    )
    ledger.revoke_account(acc)
    out = ledger.apply_approval(a, True)
    assert out.applied is True and out.approved is False and out.reason == "revoked"
    assert ledger.balance(acc) == 0 and ledger.approval(a)["status"] == "rejected"


def test_approval_same_id_cannot_pay_twice_in_two_threads(tmp_path):
    path = str(tmp_path / "l.db")
    a = Ledger(path)
    acc = a.create_account("h")
    ap = a.create_approval(
        "compensation", {"account_id": acc, "amount": 700, "reason": "r"}
    )
    ledgers = [Ledger(path), Ledger(path)]
    try:
        results = run_in_two_threads(
            lambda i: ledgers[i].apply_approval(ap, True).applied
        )
        assert sorted(results) == [False, True] and a.balance(acc) == 700
    finally:
        for led in [a, *ledgers]:
            led.close()


def test_note_once_and_deferred(ledger):
    assert ledger.note_once("k", "a") is True and ledger.note_once("k", "a") is False
    assert ledger.note_once("k", "b") is True
    assert (
        ledger.defer("refund", "x", "d1") is True
        and ledger.defer("refund", "x", "d2") is False
    )
    ledger.defer("refund", "y")
    first = ledger.deferred("refund")
    assert (
        [d["key"] for d in first] == ["x", "y"]
        and first[0]["data"] == "d1"
        and first[0]["last_try"] is None
    )
    assert ledger.touch_deferred("refund", "x", ok=False) == 1
    assert ledger.touch_deferred("refund", "x", ok=False) == 2
    assert [d["key"] for d in ledger.deferred("refund")] == ["y", "x"]
    assert len(ledger.deferred("refund", limit=1)) == 1
    assert ledger.touch_deferred("refund", "x", ok=True) == 0
    ledger.resolve_deferred("refund", "x")
    assert [d["key"] for d in ledger.deferred("refund")] == ["y"]
    assert ledger.deferred("other") == []


def test_marks_and_oldest_payment(ledger, acc):
    assert ledger.get_mark("m") is None and ledger.oldest_payment_at() is None
    at = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    ledger.set_mark("m", at)
    assert ledger.get_mark("m") == at
    register_payment(ledger, acc, "p1", 100, "u")
    assert ledger.oldest_payment_at() is not None
    with pytest.raises(ValueError):
        ledger.set_mark("m", datetime(2026, 1, 1))


def test_notice_queue(ledger):
    n1 = ledger.enqueue_notice("один")
    n2 = ledger.enqueue_notice("два", approval_id=None)
    assert [n["id"] for n in ledger.unsent_notices()] == [n1, n2]
    assert ledger.fail_notice(n1) == 1 and ledger.fail_notice(n1) == 2
    ledger.mark_notice_sent(n1)
    ledger.drop_notice(n2)
    assert ledger.unsent_notices() == []
    with pytest.raises(ValueError):
        ledger.enqueue_notice("я" * (MAX_TEXT + 1))
    with pytest.raises(ValueError):
        ledger.enqueue_notice("")


def test_split_notice():
    assert split_notice("коротко") == ["коротко"]
    text = "\n".join(["а" * 900] * 5)
    parts = split_notice(text)
    assert all(len(p) <= MAX_TEXT for p in parts) and "\n".join(parts) == text
    long = "б" * (MAX_TEXT * 2 + 5)
    parts = split_notice(long)
    assert all(len(p) <= MAX_TEXT for p in parts) and "".join(parts) == long


def test_events_and_calls(ledger, acc):
    ledger.add_event("a", "первое", acc)
    ledger.add_event("b", "второе")
    assert [e["kind"] for e in ledger.events()] == ["b", "a"]
    assert ledger.last_event_at("a") is not None and ledger.last_event_at("zzz") is None
    ledger.log_mcp_call(
        "cashier", "create_payment", {"amount": {"value": "1.00"}}, True, "ok"
    )
    call = ledger.mcp_calls()[0]
    assert call["args"] == {"amount": {"value": "1.00"}} and call["ok"] is True
    ledger.add_event("long", "x" * (MAX_TEXT * 2))
    assert len(ledger.events(1)[0]["text"]) == MAX_TEXT


def test_old_events_are_purged_on_start(tmp_path):
    path = str(tmp_path / "l.db")
    a = Ledger(path)
    a.add_event("old", "x")
    a._db.execute("UPDATE events SET created_at = '2020-01-01T00:00:00+00:00'")
    a._db.execute(
        "INSERT INTO mcp_calls(actor,tool,args,ok,summary,created_at) VALUES ('a','t','{}',1,'','2020-01-01T00:00:00+00:00')"
    )
    a.close()
    b = Ledger(path)
    assert b.events() == [] and b.mcp_calls() == []
    b.close()


def test_revenue(ledger, acc):
    funded(ledger, acc)
    ledger.charge(acc, 500, "a")
    e = ledger.charge(acc, 300, "b")
    ledger.reverse(e)
    assert ledger.revenue(hour_ago()) == 500
    assert ledger.revenue(datetime.now(UTC) + timedelta(hours=1)) == 0


def test_event_throttle(ledger, acc):
    now = [0.0]
    th = EventThrottle(ledger, 60, clock=lambda: now[0])
    th.event("slow", "раз", acc)
    th.event("slow", "два", acc)
    th.event("slow", "три", acc)
    th.event("slow", "другой счёт", acc + 1)
    th.event("fast", "другой вид", acc)
    assert len(ledger.events()) == 3
    now[0] = 61
    th.event("slow", "четыре", acc)
    events = ledger.events()
    assert (
        len(events) == 4
        and "2" in events[0]["text"]
        and events[0]["text"].startswith("четыре")
    )


def test_create_account_validation(ledger):
    with pytest.raises(ValueError):
        ledger.create_account("")
    ledger.create_account("dup")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.create_account("dup")


def test_reserve_for_unknown_account(ledger):
    with pytest.raises(ValueError):
        ledger.reserve_payment(404, 100)


def test_reduce_payment_amount_only_down_and_only_before_credit(ledger, acc):
    register_payment(ledger, acc, "p-red", 30000, "u")
    row = ledger.payment("p-red").row_id
    for bad in (0, -1, 5.0, True):
        with pytest.raises(ValueError):
            ledger.reduce_payment_amount(row, bad)
    assert ledger.reduce_payment_amount(row, 30000) is False  # не меньше
    assert ledger.reduce_payment_amount(row, 40000) is False  # вверх нельзя
    assert ledger.reduce_payment_amount(row, 10000) is True
    with pytest.raises(ValueError):
        ledger.credit_payment("p-red", 30000)  # строка теперь на 10000
    assert ledger.credit_payment("p-red", 10000) is True
    assert ledger.reduce_payment_amount(row, 5000) is False  # зачисленную не трогаем
    assert ledger.balance(acc) == 10000
    assert ledger.reduce_payment_amount(999, 1) is False


def test_payment_exposes_credited_at(ledger, acc):
    register_payment(ledger, acc, "p-at", 10000, "u")
    assert ledger.payment("p-at").credited_at is None
    ledger.credit_payment("p-at", 10000)
    assert ledger.payment("p-at").credited_at is not None


# --- квитанции: выдача без долгой транзакции ---------------------------------


def _closed_charge(ledger, acc, amount=500):
    entry = ledger.charge(acc, amount, "search")
    assert ledger.close_charge(entry) is True
    return entry


def _unsigned(entry, calls=None):
    """Сборщик квитанции без подписи: журналу нужно только тело."""

    def build(seq, prev):
        if calls is not None:
            calls.append((entry, seq, prev))
        return {"body": {"seq": seq, "prev": prev, "entry": entry}}

    return build


def _assert_chain_whole(chain):
    prev = ""
    for number, receipt in enumerate(chain, start=1):
        assert (receipt["body"]["seq"], receipt["body"]["prev"]) == (number, prev)
        prev = body_hash(receipt["body"])


def test_receipt_is_built_outside_the_write_transaction(tmp_path):
    """Пока идёт подпись, второе соединение пишет в базу, а не ждёт замка."""
    path = str(tmp_path / "gw.db")
    ledger, other = Ledger(path), Ledger(path)
    acc = ledger.create_account("h")
    funded(ledger, acc)
    entry = _closed_charge(ledger, acc)
    charged = []

    def build(seq, prev):
        charged.append(other.charge(acc, 500, "search"))
        return {"body": {"seq": seq, "prev": prev}}

    receipt = ledger.add_receipt(entry, build)
    assert receipt["body"]["seq"] == 1 and len(charged) == 1
    assert ledger.balance(acc) == 10000 - 500 * 2
    ledger.close()
    other.close()


def test_receipt_is_rebuilt_when_the_head_moved_during_signing(ledger, acc):
    """Пока подписывалась одна квитанция, выдана другая: первая обязана встать
    после неё с новой ссылкой, а не вторым номером 1."""
    funded(ledger, acc)
    slow, fast = _closed_charge(ledger, acc), _closed_charge(ledger, acc)
    calls = []

    def build(seq, prev):
        if not calls:
            ledger.add_receipt(fast, _unsigned(fast))
        calls.append((seq, prev))
        return {"body": {"seq": seq, "prev": prev, "entry": slow}}

    receipt = ledger.add_receipt(slow, build)
    chain = ledger.receipts()
    assert [r["body"]["entry"] for r in chain] == [fast, slow]
    assert receipt == chain[1] and calls == [(1, ""), (2, body_hash(chain[0]["body"]))]
    _assert_chain_whole(chain)


def test_same_charge_from_two_threads_gets_one_receipt(ledger, acc):
    funded(ledger, acc)
    entry = _closed_charge(ledger, acc)

    def build(seq, prev):
        time.sleep(0.02)
        return {"body": {"seq": seq, "prev": prev, "by": threading.get_ident()}}

    first, second = run_in_two_threads(lambda _i: ledger.add_receipt(entry, build))
    assert first == second == ledger.receipt(entry)
    assert len(ledger.receipts()) == 1


def test_two_connections_in_two_threads_keep_one_chain(tmp_path):
    """Замок у каждого соединения свой: сплошную нумерацию держит сама вставка."""
    path = str(tmp_path / "gw.db")
    ledgers = [Ledger(path), Ledger(path)]
    acc = ledgers[0].create_account("h")
    funded(ledgers[0], acc)
    entries = [[_closed_charge(ledgers[0], acc) for _ in range(6)] for _ in range(2)]

    def slow(entry):
        def build(seq, prev):
            time.sleep(0.005)
            return {"body": {"seq": seq, "prev": prev, "entry": entry}}

        return build

    def issue(i):
        return [ledgers[i].add_receipt(e, slow(e)) for e in entries[i]]

    issued = run_in_two_threads(issue)
    chain = ledgers[0].receipts()
    assert len(chain) == 12
    _assert_chain_whole(chain)
    assert sorted(r["body"]["entry"] for r in chain) == sorted(entries[0] + entries[1])
    assert all(r in chain for r in issued[0] + issued[1])
    for led in ledgers:
        led.close()


@pytest.mark.parametrize(
    "body",
    [
        lambda seq, prev: {"seq": seq + 1, "prev": prev},
        lambda seq, prev: {"seq": seq, "prev": "чужая"},
        lambda seq, prev: {"prev": prev},
    ],
)
def test_receipt_with_wrong_place_in_chain_is_not_stored(ledger, acc, body):
    """Сборщик вернул не то место в цепочке: писать такое нельзя, повторять
    бессмысленно."""
    funded(ledger, acc)
    entry = _closed_charge(ledger, acc)
    with pytest.raises(ValueError, match="квитанци"):
        ledger.add_receipt(entry, lambda seq, prev: {"body": body(seq, prev)})
    assert ledger.receipts() == [] and ledger.receipt(entry) is None


def test_failed_build_leaves_no_receipt_and_no_open_transaction(ledger, acc):
    funded(ledger, acc)
    entry = _closed_charge(ledger, acc)

    def broken(seq, prev):
        raise RuntimeError("ключ недоступен")

    with pytest.raises(RuntimeError):
        ledger.add_receipt(entry, broken)
    assert ledger.receipts() == [] and ledger.balance(acc) == 10000 - 500
    assert ledger.add_receipt(entry, _unsigned(entry))["body"]["seq"] == 1


def test_head_hash_comes_from_the_body_not_from_the_column(ledger, acc):
    """Колонку hash поправили в обход шлюза: наружу на заверение и в следующую
    квитанцию должен уйти хэш того тела, что лежит в журнале."""
    funded(ledger, acc)
    entry = _closed_charge(ledger, acc)
    first = ledger.add_receipt(entry, _unsigned(entry))
    honest = body_hash(first["body"])
    assert ledger.receipt_head() == (1, honest)
    ledger._db.execute("DROP TRIGGER receipts_no_update")
    ledger._db.execute("UPDATE receipts SET hash = ? WHERE seq = 1", ("f" * 64,))
    assert ledger.receipt_head() == (1, honest)
    entry = _closed_charge(ledger, acc)
    second = ledger.add_receipt(entry, _unsigned(entry))
    assert second["body"]["prev"] == honest
    assert ledger.receipt_head() == (2, body_hash(second["body"]))


def test_empty_journal_has_no_head(ledger):
    assert ledger.receipt_head() is None
