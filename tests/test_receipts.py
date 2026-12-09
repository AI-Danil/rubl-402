"""Квитанция об оплате: три подписи (Ed25519, ML-DSA-65, ГОСТ 34.10-2012) и цепочка.

Квитанция действительна, только если верны все подписи: постквантовая защищает от
будущего взлома классических, классические — от ошибки в молодой ML-DSA.
"""

import asyncio
import base64
import contextlib
import copy
import json
import sqlite3
import time

import pytest
from fakes import FakeUpstream
from helpers import (
    make_prices,
    make_settings,
    mcp_session,
    open_charges,
    register_payment,
)

from rubl402 import receipts
from rubl402.gateway import Gateway
from rubl402.receipts import ReceiptSigner

SECRET = "s" * 40
OTHER = "t" * 40
BODY = {"v": 1, "tool": "search", "amount_kopecks": 500}


@pytest.fixture
def signer():
    return ReceiptSigner(SECRET)


@pytest.fixture
def signed_gw(ledger, prices, upstream, stub_cashier, signer):
    return Gateway(ledger, prices, upstream, stub_cashier, receipts=signer)


def receipt_of(out):
    return out.meta[receipts.META_KEY]


# --- ключи ------------------------------------------------------------------


@pytest.mark.parametrize("secret", ["", "короткий", "x" * 31, None])
def test_short_secret_is_refused(secret):
    with pytest.raises(ValueError, match="RECEIPT_SECRET_KEY"):
        ReceiptSigner(secret)


def test_keys_are_stable_for_one_secret_and_differ_for_another():
    assert ReceiptSigner(SECRET).public_keys() == ReceiptSigner(SECRET).public_keys()
    assert ReceiptSigner(SECRET).key_id != ReceiptSigner(OTHER).key_id


def test_public_keys_hold_no_secret_and_name_both_algorithms(signer):
    keys = signer.public_keys()
    assert keys["alg"] == "Ed25519+ML-DSA-65+GOST-34.10-2012-256"
    assert keys["key_id"] == signer.key_id
    assert len(base64.b64decode(keys["keys"]["gost-34.10-2012-256"])) == 64
    assert len(base64.b64decode(keys["keys"]["ed25519"])) == 32
    assert len(base64.b64decode(keys["keys"]["ml-dsa-65"])) == 1952
    assert SECRET not in json.dumps(keys) and SECRET not in repr(signer)


# --- подпись и проверка -----------------------------------------------------


def test_signed_receipt_verifies(signer):
    receipt = signer.sign(BODY)
    assert receipts.verify(receipt, signer.public_keys()) is True
    assert len(base64.b64decode(receipt["signatures"]["ml-dsa-65"])) == 3309


def test_changed_amount_fails(signer):
    receipt = signer.sign(BODY)
    receipt["body"]["amount_kopecks"] = 1
    assert receipts.verify(receipt, signer.public_keys()) is False


def test_foreign_signer_fails(signer):
    receipt = ReceiptSigner(OTHER).sign(BODY)
    assert receipts.verify(receipt, signer.public_keys()) is False


@pytest.mark.parametrize("name", ["ed25519", "ml-dsa-65", "gost-34.10-2012-256"])
def test_each_signature_is_required(signer, name):
    """Одной верной подписи мало: вторая отсутствует или взята от чужого ключа."""
    keys = signer.public_keys()
    missing = signer.sign(BODY)
    del missing["signatures"][name]
    assert receipts.verify(missing, keys) is False
    swapped = signer.sign(BODY)
    swapped["signatures"][name] = ReceiptSigner(OTHER).sign(BODY)["signatures"][name]
    assert receipts.verify(swapped, keys) is False


@pytest.mark.parametrize(
    "garbage",
    [
        None,
        "строка",
        {},
        {"body": BODY},
        {"body": BODY, "signatures": "нет"},
        {"body": BODY, "signatures": {"ed25519": "не base64", "ml-dsa-65": "!"}},
        {"body": BODY, "signatures": {"ed25519": 5, "ml-dsa-65": None}},
    ],
)
def test_garbage_is_false_not_an_exception(signer, garbage):
    assert receipts.verify(garbage, signer.public_keys()) is False
    assert receipts.verify(signer.sign(BODY), garbage) is False


def test_key_order_in_body_does_not_matter(signer):
    receipt = signer.sign({"b": 1, "a": "ё"})
    receipt["body"] = {"a": "ё", "b": 1}
    assert receipts.verify(receipt, signer.public_keys()) is True


def test_streebog_matches_the_standard():
    """Контрольный пример М1 из ГОСТ 34.11-2012 (RFC 6986, 10.1.1)."""
    message = b"012345678901234567890123456789012345678901234567890123456789012"
    assert receipts._streebog(message).hex() == (
        "9d151eefd8590b89daa6ba6cb74af9275dd051026bb149a452fd84e5e57b5500"
    )


def test_gost_signature_is_repeatable_and_bound_to_the_message(signer):
    """k выводится из ключа и сообщения: одинаковое сообщение — одинаковая подпись,
    разные сообщения — разные r (иначе по двум подписям вычисляется ключ)."""
    first = base64.b64decode(signer.sign(BODY)["signatures"]["gost-34.10-2012-256"])
    again = base64.b64decode(signer.sign(BODY)["signatures"]["gost-34.10-2012-256"])
    other = base64.b64decode(
        signer.sign({**BODY, "amount_kopecks": 501})["signatures"][
            "gost-34.10-2012-256"
        ]
    )
    assert first == again and len(first) == 64 and first[:32] != other[:32]
    # библиотека затирает переданный ей ключ: третья подпись подряд обязана сойтись
    assert receipts.verify(signer.sign(BODY), signer.public_keys()) is True


def test_detail_names_the_failed_signature(signer):
    receipt = signer.sign(BODY)
    receipt["signatures"]["ml-dsa-65"] = ReceiptSigner(OTHER).sign(BODY)["signatures"][
        "ml-dsa-65"
    ]
    assert receipts.verify_detail(receipt, signer.public_keys()) == {
        "ed25519": True,
        "ml-dsa-65": False,
        "gost-34.10-2012-256": True,
    }


def test_keys_list_decides_which_signatures_are_needed(signer):
    """Список ключей без обязательной подписи или с неизвестной ничего не подтверждает."""
    receipt, keys = signer.sign(BODY), signer.public_keys()
    without_pq = {"keys": {k: v for k, v in keys["keys"].items() if k != "ml-dsa-65"}}
    unknown = {"keys": {**keys["keys"], "rsa": keys["keys"]["ed25519"]}}
    assert receipts.verify(receipt, without_pq) is False
    assert receipts.verify(receipt, unknown) is False
    assert receipts.verify_cached(receipt, keys) is True
    receipt["body"]["amount_kopecks"] = 1
    assert receipts.verify_cached(receipt, keys) is False


# --- строгая проверка: набор подписей, конверт, числа -------------------------

NAMES = ("ed25519", "ml-dsa-65", "gost-34.10-2012-256")


@pytest.mark.parametrize("name", NAMES)
def test_three_signatures_are_needed_whatever_the_keys_list_says(signer, name):
    """Список ключей без одного алгоритма не делает квитанцию «подписанной двумя»."""
    receipt, keys = signer.sign(BODY), signer.public_keys()
    fewer = {**keys, "keys": {k: v for k, v in keys["keys"].items() if k != name}}
    stripped = copy.deepcopy(receipt)
    del stripped["signatures"][name]
    assert receipts.verify(stripped, fewer) is False
    assert receipts.verify(receipt, fewer) is False
    assert receipts.verify(stripped, keys) is False
    assert receipts.verify_cached(stripped, fewer) is False


def test_unknown_extra_algorithm_is_refused(signer):
    receipt, keys = signer.sign(BODY), signer.public_keys()
    more_keys = {**keys, "keys": {**keys["keys"], "rsa": keys["keys"]["ed25519"]}}
    more_signed = copy.deepcopy(receipt)
    more_signed["signatures"]["rsa"] = receipt["signatures"]["ed25519"]
    assert receipts.verify(receipt, more_keys) is False
    assert receipts.verify(more_signed, keys) is False
    assert receipts.verify(more_signed, more_keys) is False
    assert receipts.verify(receipt, keys) is True


def _alg_none(receipt, keys):
    receipt["alg"] = "none"


def _alg_missing(receipt, keys):
    del receipt["alg"]


def _foreign_key_id(receipt, keys):
    receipt["key_id"] = ReceiptSigner(OTHER).key_id


def _key_id_missing(receipt, keys):
    del receipt["key_id"]


def _extra_field(receipt, keys):
    receipt["note"] = "оплачено дважды"


def _keys_alg_none(receipt, keys):
    receipt["alg"] = keys["alg"] = "none"


def _keys_without_key_id(receipt, keys):
    del keys["key_id"]
    del receipt["key_id"]


@pytest.mark.parametrize(
    "spoil",
    [
        _alg_none,
        _alg_missing,
        _foreign_key_id,
        _key_id_missing,
        _extra_field,
        _keys_alg_none,
        _keys_without_key_id,
    ],
)
def test_envelope_is_checked_not_only_signatures(signer, spoil):
    """Подписи верны, но конверт изменён: alg, key_id или постороннее поле."""
    receipt, keys = signer.sign(BODY), signer.public_keys()
    spoil(receipt, keys)
    assert all(receipts.verify_detail(receipt, keys).values())  # подписи целы
    assert receipts.verify(receipt, keys) is False
    assert receipts.verify_cached(receipt, keys) is False


def _sign_as_is(signer, body):
    """Подписи владельца ключа под телом как есть, в обход запретов sign."""
    message = (
        receipts._CONTEXT
        + b"\n"
        + json.dumps(
            body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )
    return {
        "body": body,
        "alg": receipts.ALG,
        "key_id": signer.key_id,
        "signatures": {
            "ed25519": receipts._b64(signer._ed.sign(message)),
            "ml-dsa-65": receipts._b64(signer._ml.sign(message, receipts._CONTEXT)),
            "gost-34.10-2012-256": receipts._b64(signer._sign_gost(message)),
        },
    }


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), 1.5, 500.0, [1, [0.5]]]
)
def test_float_in_body_is_not_signed_and_not_accepted(signer, bad):
    """Деньги — целые копейки; NaN и Infinity вдобавок не JSON, и чужой
    проверяющий разобрал бы такие байты по-своему."""
    body = {**BODY, "amount_kopecks": bad}
    with pytest.raises(ValueError):
        signer.sign(body)
    forged = _sign_as_is(signer, body)
    keys = signer.public_keys()
    assert receipts.verify(forged, keys) is False
    assert receipts.verify_cached(forged, keys) is False
    assert receipts.check_chain([forged], keys) == 1
    # сама обходная подпись исправна: целое тело с ней проходит
    assert receipts.verify(_sign_as_is(signer, BODY), keys) is True


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_canonical_refuses_non_json_numbers(bad):
    with pytest.raises(ValueError):
        receipts.canonical({"q": bad})
    with pytest.raises(ValueError):
        receipts.digest([bad])


def test_finite_float_in_arguments_still_has_a_digest():
    """Аргументы покупателя (координаты, доли) — не тело квитанции: в него идёт
    только их хэш, строкой."""
    assert receipts.digest({"lat": 59.93}) == receipts.digest({"lat": 59.93})
    assert receipts.digest({"lat": 59.93}) != receipts.digest({"lat": 59.94})


# --- журнал квитанций -------------------------------------------------------


def _charge(ledger, acc, amount=500):
    entry = ledger.charge(acc, amount, "search")
    assert ledger.close_charge(entry) is True
    return entry


def _issue(ledger, signer, entry):
    return ledger.add_receipt(
        entry, lambda seq, prev: signer.sign({"seq": seq, "prev": prev, "entry": entry})
    )


def test_receipts_form_a_chain(ledger, acc_with_10000, signer):
    first = _issue(ledger, signer, _charge(ledger, acc_with_10000))
    second = _issue(ledger, signer, _charge(ledger, acc_with_10000))
    assert (first["body"]["seq"], first["body"]["prev"]) == (1, "")
    assert second["body"]["seq"] == 2
    assert second["body"]["prev"] == receipts.body_hash(first["body"])
    assert receipts.check_chain(ledger.receipts(), signer.public_keys()) is None


def test_one_receipt_per_charge(ledger, acc_with_10000, signer):
    entry = _charge(ledger, acc_with_10000)
    first = _issue(ledger, signer, entry)
    assert _issue(ledger, signer, entry) == first
    assert len(ledger.receipts()) == 1 and ledger.receipt(entry) == first


def test_receipts_are_append_only(ledger, acc_with_10000, signer):
    _issue(ledger, signer, _charge(ledger, acc_with_10000))
    for sql in ("UPDATE receipts SET receipt = '{}'", "DELETE FROM receipts"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger._db.execute(sql)


def test_chain_check_names_the_first_broken_place(ledger, acc_with_10000, signer):
    for _ in range(3):
        _issue(ledger, signer, _charge(ledger, acc_with_10000))
    keys = signer.public_keys()
    chain = ledger.receipts()
    # вырезанная из середины квитанция: подписи целы, связь разорвана
    assert receipts.check_chain([chain[0], chain[2]], keys) == 2
    forged = copy.deepcopy(chain)
    forged[1]["body"]["entry"] = 999
    assert receipts.check_chain(forged, keys) == 2
    assert receipts.check_chain(chain[1:], keys) == 1  # начало не с первой


def _issue_as(ledger, signer, entry, gateway):
    return ledger.add_receipt(
        entry,
        lambda seq, prev: signer.sign({"seq": seq, "prev": prev, "gateway": gateway}),
    )


def test_chain_of_two_gateways_is_broken(ledger, acc_with_10000, signer):
    """Квитанции чужого шлюза, подписанные тем же ключом, в журнал не вклеить."""
    _issue_as(ledger, signer, _charge(ledger, acc_with_10000), "aaaaaaaa")
    _issue_as(ledger, signer, _charge(ledger, acc_with_10000), "aaaaaaaa")
    _issue_as(ledger, signer, _charge(ledger, acc_with_10000), "bbbbbbbb")
    keys = signer.public_keys()
    chain = ledger.receipts()
    assert receipts.check_chain(chain[:2], keys) is None
    assert receipts.check_chain(chain, keys) == 3


def test_chain_is_checked_against_the_expected_gateway(ledger, acc_with_10000, signer):
    """Целая цепочка, перенесённая в базу другого шлюза, рвётся на первой записи."""
    for _ in range(2):
        _issue_as(ledger, signer, _charge(ledger, acc_with_10000), "aaaaaaaa")
    keys = signer.public_keys()
    chain = ledger.receipts()
    assert receipts.check_chain(chain, keys, expected_gateway="aaaaaaaa") is None
    assert receipts.check_chain(chain, keys, expected_gateway="bbbbbbbb") == 1
    assert receipts.check_chain(chain, keys, expected_gateway="") == 1


def test_chain_without_gateway_field_fails_the_expected_gateway(
    ledger, acc_with_10000, signer
):
    _issue(ledger, signer, _charge(ledger, acc_with_10000))
    keys = signer.public_keys()
    assert receipts.check_chain(ledger.receipts(), keys) is None
    assert receipts.check_chain(ledger.receipts(), keys, expected_gateway="a") == 1


# --- шлюз -------------------------------------------------------------------


async def test_paid_call_returns_a_receipt_for_the_charge(
    signed_gw, ledger, upstream, signer, acc_with_10000
):
    upstream.reply_structured = {"found": 3}
    out = await signed_gw.call(acc_with_10000, "search", {"q": "x"})
    receipt = receipt_of(out)
    body = receipt["body"]
    assert receipts.verify(receipt, signer.public_keys()) is True
    assert (out.text, out.structured) == ("результат", {"found": 3})
    assert body["tool"] == "search" and body["currency"] == "RUB"
    assert body["amount_kopecks"] == 500 == 10000 - ledger.balance(acc_with_10000)
    assert body["account"] == acc_with_10000
    assert body["gateway"] == ledger.gateway_tag()
    assert body["arguments_sha256"] == receipts.digest({"q": "x"})
    assert body["result_sha256"] == receipts.digest(
        {"text": "результат", "structured": {"found": 3}, "parts": []}
    )
    assert ledger.receipt(body["entry"]) == receipt and open_charges(ledger) == []


async def test_second_call_links_to_the_first(
    signed_gw, ledger, signer, acc_with_10000
):
    first = receipt_of(await signed_gw.call(acc_with_10000, "search", {}))
    second = receipt_of(await signed_gw.call(acc_with_10000, "company_check", {}))
    assert second["body"]["prev"] == receipts.body_hash(first["body"])
    assert second["body"]["amount_kopecks"] == 1500
    assert receipts.check_chain(ledger.receipts(), signer.public_keys()) is None


async def test_no_receipt_without_money_taken(
    signed_gw, ledger, upstream, acc_with_10000
):
    free = await signed_gw.call(acc_with_10000, "ping", {})
    unpaid = await signed_gw.call(ledger.create_account("без денег"), "search", {})
    upstream.fail_next = True
    reversed_ = await signed_gw.call(acc_with_10000, "search", {})
    assert (free.is_error, unpaid.is_error, reversed_.is_error) == (False, True, True)
    assert free.meta is None and unpaid.meta is None and reversed_.meta is None
    assert ledger.receipts() == [] and ledger.balance(acc_with_10000) == 10000


async def test_gateway_without_key_gives_no_receipt(gw, ledger, acc_with_10000):
    out = await gw.call(acc_with_10000, "search", {})
    assert out.is_error is False and out.meta is None and ledger.receipts() == []


async def test_broken_signer_does_not_cost_the_buyer_the_result(
    ledger, prices, upstream, stub_cashier, acc_with_10000
):
    """Списание уже закрыто: результат обязан дойти, сбой квитанции — в Журнал."""

    class Broken:
        def sign(self, body):
            raise RuntimeError("ключ недоступен")

    gw = Gateway(ledger, prices, upstream, stub_cashier, receipts=Broken())
    out = await gw.call(acc_with_10000, "search", {})
    assert (out.is_error, out.text, out.meta) == (False, "результат", None)
    assert ledger.balance(acc_with_10000) == 9500 and open_charges(ledger) == []
    assert "receipt_failed" in [e["kind"] for e in ledger.events()]


def _funded_accounts(ledger, count, amount=10000):
    accounts = []
    for i in range(count):
        acc = ledger.create_account(f"h-{i}")
        register_payment(ledger, acc, f"pay-{i}", amount, f"https://pay/{i}")
        assert ledger.credit_payment(f"pay-{i}", amount) is True
        accounts.append(acc)
    return accounts


async def test_signing_does_not_freeze_the_event_loop(signed_gw, ledger, signer):
    """Пока шлюз подписывает квитанции, остальные запросы должны обслуживаться:
    тикер замеряет, на сколько цикл событий переставал отвечать."""
    calls = 32
    accounts = _funded_accounts(ledger, calls)
    started = time.perf_counter()
    for _ in range(3):
        signer.sign(BODY)
    one_signature = (time.perf_counter() - started) / 3
    worst, running = 0.0, True

    async def ticker():
        nonlocal worst
        last = time.perf_counter()
        while running:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            worst, last = max(worst, now - last), now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    outs = await asyncio.gather(*(signed_gw.call(a, "search", {}) for a in accounts))
    running = False
    await task
    assert all(receipts.META_KEY in (o.meta or {}) for o in outs)
    # подряд в цикле событий было бы one_signature * calls
    assert worst < one_signature * calls / 4


async def test_parallel_paid_calls_keep_the_chain_whole(signed_gw, ledger, signer):
    price = make_prices().price("search")
    accounts = _funded_accounts(ledger, 6, amount=price * 4)
    outs = await asyncio.gather(
        *(signed_gw.call(a, "search", {"n": i}) for a in accounts for i in range(4))
    )
    issued = [receipt_of(o) for o in outs]
    chain = ledger.receipts()
    assert all(o.is_error is False for o in outs)
    assert [r["body"]["seq"] for r in chain] == list(range(1, 25))
    assert (
        receipts.check_chain(chain, signer.public_keys(), ledger.gateway_tag()) is None
    )
    assert sorted(r["body"]["seq"] for r in issued) == list(range(1, 25))
    assert all(ledger.receipt(r["body"]["entry"]) == r for r in issued)
    assert len({r["body"]["entry"] for r in issued}) == 24
    assert sum(r["body"]["amount_kopecks"] for r in chain) == price * 24
    assert [ledger.balance(a) for a in accounts] == [0] * 6
    assert open_charges(ledger) == []


async def test_two_gateways_on_one_ledger_share_the_chain(
    ledger, prices, stub_cashier, signer
):
    """Замок одного шлюза второму не указ: целость держит проверка при вставке."""
    one = Gateway(ledger, prices, FakeUpstream(), stub_cashier, receipts=signer)
    two = Gateway(ledger, prices, FakeUpstream(), stub_cashier, receipts=signer)
    accounts = _funded_accounts(ledger, 8)
    outs = await asyncio.gather(
        *((one, two)[i % 2].call(a, "search", {}) for i, a in enumerate(accounts))
    )
    assert sorted(receipt_of(o)["body"]["seq"] for o in outs) == list(range(1, 9))
    assert receipts.check_chain(ledger.receipts(), signer.public_keys()) is None


async def test_receipt_survives_float_arguments(signed_gw, signer, acc_with_10000):
    out = await signed_gw.call(acc_with_10000, "search", {"lat": 59.93, "lon": 30.3})
    receipt = receipt_of(out)
    assert receipts.verify(receipt, signer.public_keys()) is True
    assert receipt["body"]["arguments_sha256"] == receipts.digest(
        {"lat": 59.93, "lon": 30.3}
    )


async def test_receipt_is_not_live_unless_the_gateway_is_told_so(
    signed_gw, ledger, prices, upstream, stub_cashier, signer, acc_with_10000
):
    """Умолчание — «деньги ненастоящие»: забытая настройка не выдаст тестовую
    квитанцию за боевую."""
    quiet = receipt_of(await signed_gw.call(acc_with_10000, "search", {}))
    live_gw = Gateway(
        ledger, prices, upstream, stub_cashier, receipts=signer, livemode=True
    )
    live = receipt_of(await live_gw.call(acc_with_10000, "search", {}))
    keys = signer.public_keys()
    assert quiet["body"]["livemode"] is False and live["body"]["livemode"] is True
    assert receipts.verify(quiet, keys) and receipts.verify(live, keys)
    # признак под подписью: тестовую квитанцию в боевую не переправить
    quiet["body"]["livemode"] = True
    assert receipts.verify(quiet, keys) is False


async def test_receipt_stops_being_live_once_test_money_is_credited(
    ledger, prices, upstream, stub_cashier, signer, acc_with_10000
):
    """Шлюз запущен как боевой, но ЮKassa прислала платёж тестового магазина:
    с этой минуты на счетах не только настоящие деньги, и «боевой» в квитанции
    было бы неправдой."""
    gw = Gateway(ledger, prices, upstream, stub_cashier, receipts=signer, livemode=True)
    before = receipt_of(await gw.call(acc_with_10000, "search", {}))
    assert ledger.note_once("test_payment", "seen") is True
    after = receipt_of(await gw.call(acc_with_10000, "search", {}))
    assert before["body"]["livemode"] is True and after["body"]["livemode"] is False
    assert receipts.verify(after, signer.public_keys()) is True


@pytest.mark.parametrize("value", ["false", "true", 1, 0, None])
def test_livemode_must_be_a_real_boolean(
    ledger, prices, upstream, stub_cashier, signer, value
):
    """Строка "false" истинна: по ней тестовый шлюз стал бы боевым."""
    with pytest.raises(TypeError, match="livemode"):
        Gateway(ledger, prices, upstream, stub_cashier, receipts=signer, livemode=value)


async def test_receipt_body_holds_only_integers_and_strings(
    signed_gw, upstream, acc_with_10000
):
    upstream.reply_structured = {"score": 0.5}
    body = receipt_of(await signed_gw.call(acc_with_10000, "search", {"x": 1.5}))[
        "body"
    ]
    assert {type(v) for v in body.values()} <= {int, str, bool}


# --- приложение -------------------------------------------------------------


def test_short_key_in_settings_stops_the_start(tmp_path):
    from rubl402.app import build_app

    settings = make_settings(tmp_path, receipt_secret_key="коротко")
    with pytest.raises(ValueError, match="RECEIPT_SECRET_KEY"):
        build_app(settings, yookassa=object(), upstream=FakeUpstream())


async def test_app_publishes_keys_and_sends_receipt_in_meta(tmp_path):
    import httpx2
    from fakes import FakeYooKassa

    from rubl402.app import build_app
    from rubl402.auth import hash_key

    settings = make_settings(tmp_path, receipt_secret_key=SECRET)
    app = build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())
    ledger = app.state.ledger
    acc = ledger.create_account(hash_key("r402_" + "k" * 12))
    register_payment(ledger, acc, "pay-1", 10000, "https://pay/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://localhost:8000"
        ) as http:
            reply = await http.get(receipts.KEYS_PATH)
        keys = reply.json()
        async with mcp_session(app, "r402_" + "k" * 12) as session:
            result = await session.call_tool("search", {"q": "x"})
    assert reply.status_code == 200 and keys == ReceiptSigner(SECRET).public_keys()
    receipt = result.meta[receipts.META_KEY]
    assert receipts.verify(receipt, keys) is True
    assert receipt["body"]["amount_kopecks"] == 500


async def test_app_without_key_has_no_keys_page(tmp_path):
    import httpx2
    from fakes import FakeYooKassa

    from rubl402.app import build_app

    app = build_app(
        make_settings(tmp_path), yookassa=FakeYooKassa(), upstream=FakeUpstream()
    )
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://localhost:8000"
    ) as http:
        reply = await http.get(receipts.KEYS_PATH)
    app.state.ledger.close()
    assert reply.status_code == 404


# --- команда проверки -------------------------------------------------------


def test_check_receipts_command_passes_and_catches_a_rewritten_entry(
    tmp_path, monkeypatch, capsys, signer
):
    from rubl402 import cli
    from rubl402.ledger import Ledger

    path = str(tmp_path / "gw.db")
    ledger = Ledger(path)
    acc = ledger.create_account("h")
    register_payment(ledger, acc, "pay-1", 10000, "https://pay/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    for _ in range(2):
        _issue_full(ledger, signer, _charge(ledger, acc))
    monkeypatch.setenv("RECEIPT_SECRET_KEY", SECRET)
    assert cli.main(["check-receipts", "--db", path]) == 0
    assert "Квитанций: 2" in capsys.readouterr().out
    # правка в обход шлюза: триггер снят, сумма в первой квитанции переписана
    ledger._db.execute("DROP TRIGGER receipts_no_update")
    ledger._db.execute(
        "UPDATE receipts SET receipt = replace(receipt, '\"entry\": 2', '\"entry\": 9')"
        " WHERE seq = 1"
    )
    assert ledger.receipts()[0]["body"]["entry"] == 9
    ledger.close()
    assert cli.main(["check-receipts", "--db", path]) == cli.EXIT_FAIL
    assert "на записи 1 из 2" in capsys.readouterr().err
    monkeypatch.setenv("RECEIPT_SECRET_KEY", OTHER)
    assert cli.main(["check-receipts", "--db", path]) == cli.EXIT_FAIL


def test_check_receipts_needs_a_key(tmp_path, monkeypatch, capsys):
    from rubl402 import cli

    monkeypatch.delenv("RECEIPT_SECRET_KEY", raising=False)
    monkeypatch.delenv("SAAS_SECRET_KEY", raising=False)
    assert cli.main(["check-receipts", "--db", str(tmp_path / "x.db")]) == cli.EXIT_FAIL
    assert "RECEIPT_SECRET_KEY" in capsys.readouterr().err


# --- команда проверки: сверка с заверениями и со списаниями -----------------


def _issue_full(ledger, signer, entry_id, amount=500, **changed):
    """Квитанция с теми полями, по которым команда сверяет её с журналом."""
    tag = ledger.gateway_tag()

    def build(seq, prev):
        body = {
            "v": 1,
            "gateway": tag,
            "entry": entry_id,
            "amount_kopecks": amount,
            "livemode": False,
            "seq": seq,
            "prev": prev,
        }
        return signer.sign({**body, **changed})

    return ledger.add_receipt(entry_id, build)


@pytest.fixture
def journal(tmp_path, monkeypatch, signer):
    """Файл базы с пополненным счётом; секрет проверки — в окружении."""
    from rubl402.ledger import Ledger

    path = str(tmp_path / "gw.db")
    ledger = Ledger(path)
    acc = ledger.create_account("h")
    register_payment(ledger, acc, "pay-1", 10000, "https://pay/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    monkeypatch.setenv("RECEIPT_SECRET_KEY", SECRET)
    yield path, ledger, acc
    with contextlib.suppress(sqlite3.ProgrammingError):
        ledger.close()


# годная ожидающая отметка: эти тесты сверяют хэш с журналом, а не разбор
# отметки (негодные отметки — в test_anchor_upgrade.py)
_URI = b"https://a.test"
_PENDING_PROOF = (
    b"\x08\x00"
    + bytes.fromhex("83dfe30d2ef90c8e")
    + bytes([len(_URI) + 1, len(_URI)])
    + _URI
)


def _anchor_head(ledger):
    seq, digest = ledger.receipt_head()
    ledger.add_anchor(seq, digest, "a.test", _PENDING_PROOF)
    return seq


def _around_the_gateway(path, *statements):
    """Правка файла базы напрямую, как её сделал бы владелец сервера."""
    db = sqlite3.connect(path)
    try:
        for sql, *params in statements:
            db.execute(sql, params)
        db.commit()
    finally:
        db.close()


def _check(path):
    from rubl402 import cli

    return cli.main(["check-receipts", "--db", path])


def test_check_passes_on_an_anchored_whole_journal(journal, signer, capsys):
    path, ledger, acc = journal
    for _ in range(3):
        _issue_full(ledger, signer, _charge(ledger, acc))
    _anchor_head(ledger)
    ledger.close()
    assert _check(path) == 0
    out = capsys.readouterr().out
    assert "Квитанций: 3" in out and "Заверений: 1, годных: 1" in out
    assert "не является отметкой" not in out


def test_check_catches_a_tail_cut_off_after_anchoring(journal, signer, capsys):
    path, ledger, acc = journal
    for _ in range(5):
        _issue_full(ledger, signer, _charge(ledger, acc))
    assert _anchor_head(ledger) == 5
    ledger.close()
    _around_the_gateway(
        path,
        ("DROP TRIGGER receipts_no_delete",),
        ("DELETE FROM receipts WHERE seq >= 4",),
    )
    from rubl402 import cli

    assert _check(path) == cli.EXIT_FAIL
    err = capsys.readouterr().err
    assert "№ 5" in err and "отсутствует" in err


def test_check_catches_a_journal_emptied_after_anchoring(journal, signer, capsys):
    path, ledger, acc = journal
    for _ in range(2):
        _issue_full(ledger, signer, _charge(ledger, acc))
    _anchor_head(ledger)
    ledger.close()
    _around_the_gateway(
        path, ("DROP TRIGGER receipts_no_delete",), ("DELETE FROM receipts",)
    )
    from rubl402 import cli

    assert _check(path) == cli.EXIT_FAIL
    err = capsys.readouterr().err
    assert "№ 2" in err and "отсутствует" in err


def test_check_catches_a_tail_resigned_by_the_owner(journal, signer, capsys):
    """Владелец с секретом переписал сумму во второй квитанции и переподписал
    всё после неё: подписи и связи верны, но заверен был другой хэш."""
    path, ledger, acc = journal
    for _ in range(5):
        _issue_full(ledger, signer, _charge(ledger, acc))
    _anchor_head(ledger)
    chain = ledger.receipts()
    ledger.close()
    statements, prev = [("DROP TRIGGER receipts_no_update",)], None
    for receipt in chain[1:]:
        body = dict(receipt["body"])
        if body["seq"] == 2:
            body["amount_kopecks"] = 1
        else:
            body["prev"] = prev
        resigned = signer.sign(body)
        prev = receipts.body_hash(resigned["body"])
        statements.append(
            (
                "UPDATE receipts SET receipt = ?, hash = ? WHERE seq = ?",
                json.dumps(resigned, ensure_ascii=False),
                prev,
                body["seq"],
            )
        )
    _around_the_gateway(path, *statements)
    from rubl402 import cli
    from rubl402.ledger import Ledger

    rewritten = Ledger(path)
    try:
        forged = rewritten.receipts()
        tag = rewritten.gateway_tag()
    finally:
        rewritten.close()
    # сама цепочка после переподписи безупречна — ловит только заверение
    assert receipts.check_chain(forged, signer.public_keys(), tag) is None
    assert _check(path) == cli.EXIT_FAIL
    err = capsys.readouterr().err
    assert "№ 5" in err and "изменена" in err


def test_check_refuses_the_journal_of_another_gateway(journal, signer, capsys):
    """Ключ в сервисе общий: журнал соседа с верными подписями — не этот журнал."""
    path, ledger, acc = journal
    _issue_full(ledger, signer, _charge(ledger, acc), gateway="чужой")
    ledger.close()
    from rubl402 import cli

    assert _check(path) == cli.EXIT_FAIL
    assert "на записи 1 из 1" in capsys.readouterr().err


def test_closed_charges_without_receipts_are_a_warning_not_a_failure(
    journal, signer, capsys
):
    path, ledger, acc = journal
    _issue_full(ledger, signer, _charge(ledger, acc))
    _charge(ledger, acc)  # закрыто, квитанция не выдана (receipt_failed)
    _charge(ledger, acc, 1500)
    ledger.charge(acc, 500, "search")  # открыто: вызов ещё идёт
    ledger.reverse(ledger.charge(acc, 500, "search"))  # отменено: денег не взяли
    ledger.close()
    assert _check(path) == 0
    out = capsys.readouterr().out
    assert "без квитанции: 2" in out and "журнал цел" in out


def test_no_warning_when_every_closed_charge_has_a_receipt(journal, signer, capsys):
    path, ledger, acc = journal
    _issue_full(ledger, signer, _charge(ledger, acc))
    ledger.close()
    assert _check(path) == 0
    assert "без квитанции" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "case", ["no_charge", "other_amount", "reversed", "open", "topup", "twice", "bool"]
)
def test_a_receipt_that_does_not_match_a_closed_charge_fails(
    journal, signer, capsys, case
):
    path, ledger, acc = journal
    entry = _charge(ledger, acc)
    if case == "no_charge":
        _issue_full(ledger, signer, entry, entry=999)
    elif case == "other_amount":
        _issue_full(ledger, signer, entry, amount=1)
    elif case == "reversed":
        cancelled = ledger.charge(acc, 500, "search")
        ledger.reverse(cancelled)
        _issue_full(ledger, signer, cancelled)
    elif case == "open":
        _issue_full(ledger, signer, ledger.charge(acc, 500, "search"))
    elif case == "topup":
        _issue_full(ledger, signer, entry, entry=1, amount=10000)  # запись зачисления
    elif case == "twice":
        _issue_full(ledger, signer, entry)
        _issue_full(ledger, signer, _charge(ledger, acc), entry=entry)
    else:
        _issue_full(ledger, signer, entry, amount=True)
    ledger.close()
    from rubl402 import cli

    assert _check(path) == cli.EXIT_FAIL
    err = capsys.readouterr().err
    assert "Квитанция №" in err and "списани" in err


# --- проверка одной квитанции без секрета и без базы ------------------------


@pytest.fixture
def receipt_files(tmp_path, monkeypatch, signer):
    monkeypatch.delenv("RECEIPT_SECRET_KEY", raising=False)
    monkeypatch.delenv("SAAS_SECRET_KEY", raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "нет" / "gw.db"))
    receipt = signer.sign(
        {
            "v": 1,
            "gateway": "abcd2345",
            "entry": 7,
            "amount_kopecks": 150050,
            "livemode": True,
            "seq": 12,
            "prev": "",
        }
    )
    keys = tmp_path / "keys.json"
    keys.write_text(json.dumps(signer.public_keys()), encoding="utf-8")

    def write(value, name="receipt.json"):
        path = tmp_path / name
        text = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        )
        path.write_text(text, encoding="utf-8")
        return str(path)

    return receipt, str(keys), write


def _verify(*args):
    from rubl402 import cli

    return cli.main(["verify-receipt", *args])


def test_verify_receipt_needs_no_secret_and_no_database(
    receipt_files, signer, capsys, tmp_path
):
    receipt, keys, write = receipt_files
    assert _verify(write(receipt), "--keys", keys) == 0
    out = capsys.readouterr().out
    for name in NAMES:
        assert f"{name}: верна" in out
    assert signer.key_id in out and "abcd2345" in out and "№ 12" in out
    assert "1500,50" in out and "настоящие" in out
    assert not (tmp_path / "нет").exists()
    # квитанцию можно подать и так, как она лежит в _meta ответа
    wrapped = write({receipts.META_KEY: receipt}, "meta.json")
    assert _verify(wrapped, "--keys", keys) == 0


def test_verify_receipt_names_test_money(receipt_files, signer, capsys):
    _, keys, write = receipt_files
    quiet = signer.sign({"seq": 1, "prev": "", "amount_kopecks": 5, "livemode": False})
    assert _verify(write(quiet), "--keys", keys) == 0
    out = capsys.readouterr().out
    assert "0,05" in out and "ненастоящие" in out


def _spoil_amount(receipt):
    receipt["body"]["amount_kopecks"] = 1


def _spoil_livemode(receipt):
    receipt["body"]["livemode"] = False


def _spoil_alg(receipt):
    receipt["alg"] = "none"


def _spoil_note(receipt):
    receipt["note"] = "оплачено 100000"


def _drop_signature(receipt):
    del receipt["signatures"]["ml-dsa-65"]


@pytest.mark.parametrize(
    "spoil", [_spoil_amount, _spoil_livemode, _spoil_alg, _spoil_note, _drop_signature]
)
def test_verify_receipt_refuses_a_changed_receipt(receipt_files, capsys, spoil):
    from rubl402 import cli

    receipt, keys, write = receipt_files
    spoil(receipt)
    assert _verify(write(receipt), "--keys", keys) == cli.EXIT_FAIL
    captured = capsys.readouterr()
    assert "НЕ верна" in captured.out + captured.err


def test_verify_receipt_shows_which_signature_failed(receipt_files, capsys):
    from rubl402 import cli

    receipt, keys, write = receipt_files
    receipt["signatures"]["ed25519"] = receipt["signatures"]["ed25519"][::-1]
    assert _verify(write(receipt), "--keys", keys) == cli.EXIT_FAIL
    out = capsys.readouterr().out
    assert "ed25519: НЕ верна" in out and "ml-dsa-65: верна" in out


def test_verify_receipt_with_foreign_keys_fails(receipt_files, capsys, tmp_path):
    from rubl402 import cli

    receipt, _, write = receipt_files
    foreign = write(ReceiptSigner(OTHER).public_keys(), "other.json")
    assert _verify(write(receipt), "--keys", foreign) == cli.EXIT_FAIL


@pytest.mark.parametrize(
    "content", ["", "не json", "[]", '"строка"', "{}", '{"body": 1}', "null"]
)
def test_verify_receipt_on_garbage_is_a_refusal_not_a_crash(
    receipt_files, capsys, content
):
    from rubl402 import cli

    receipt, keys, write = receipt_files
    assert _verify(write(content), "--keys", keys) == cli.EXIT_FAIL
    assert _verify(write(receipt), "--keys", write(content, "k.json")) == cli.EXIT_FAIL
    assert "Traceback" not in capsys.readouterr().err


def test_verify_receipt_without_files_is_a_refusal(receipt_files, capsys, tmp_path):
    from rubl402 import cli

    receipt, keys, write = receipt_files
    assert _verify(str(tmp_path / "нет.json"), "--keys", keys) == cli.EXIT_FAIL
    missing = str(tmp_path / "нет-ключей.json")
    assert _verify(write(receipt), "--keys", missing) == cli.EXIT_FAIL


def test_verify_receipt_does_not_print_control_characters(
    receipt_files, signer, capsys
):
    _, keys, write = receipt_files
    sly = signer.sign({"seq": 1, "prev": "", "gateway": "x\x1b[2Jy\nИтог: верна"})
    assert _verify(write(sly), "--keys", keys) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert [line for line in out.splitlines() if line.startswith("Итог")] == [
        "Итог: квитанция верна, все три подписи сошлись."
    ]
    assert "Сумма: не указано" in out


def _keys_site(monkeypatch, handler):
    import httpx2

    from rubl402 import cli

    seen = []

    def route(request):
        seen.append(str(request.url))
        return handler(request)

    monkeypatch.setattr(cli, "_keys_transport", httpx2.MockTransport(route))
    return seen


KEYS_URL = "https://shop.test" + receipts.KEYS_PATH


def test_verify_receipt_takes_keys_from_an_https_address(
    receipt_files, signer, capsys, monkeypatch
):
    import httpx2

    receipt, _, write = receipt_files
    seen = _keys_site(
        monkeypatch, lambda request: httpx2.Response(200, json=signer.public_keys())
    )
    assert _verify(write(receipt), "--keys", KEYS_URL) == 0
    assert seen == [KEYS_URL]


def test_verify_receipt_does_not_follow_redirects(receipt_files, signer, monkeypatch):
    import httpx2

    from rubl402 import cli

    receipt, _, write = receipt_files

    def handler(request):
        if request.url.host == "shop.test":
            return httpx2.Response(302, headers={"Location": "https://evil.test/k"})
        return httpx2.Response(200, json=signer.public_keys())

    seen = _keys_site(monkeypatch, handler)
    assert _verify(write(receipt), "--keys", KEYS_URL) == cli.EXIT_FAIL
    assert seen == [KEYS_URL]


def test_verify_receipt_limits_the_size_of_the_keys_answer(
    receipt_files, monkeypatch, capsys
):
    import httpx2

    from rubl402 import cli

    receipt, _, write = receipt_files
    big = b'{"keys": "' + b"A" * (cli.KEYS_MAX_BYTES + 1) + b'"}'
    _keys_site(monkeypatch, lambda request: httpx2.Response(200, content=big))
    assert _verify(write(receipt), "--keys", KEYS_URL) == cli.EXIT_FAIL


def test_verify_receipt_does_not_wait_for_slow_keys_forever(
    receipt_files, signer, monkeypatch
):
    import httpx2

    from rubl402 import cli

    receipt, _, write = receipt_files

    class Slow(httpx2.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(1000):
                await asyncio.sleep(0.05)
                yield b" "

    _keys_site(monkeypatch, lambda request: httpx2.Response(200, stream=Slow()))
    monkeypatch.setattr(cli, "KEYS_DEADLINE_S", 0.2)
    started = time.monotonic()
    assert _verify(write(receipt), "--keys", KEYS_URL) == cli.EXIT_FAIL
    assert time.monotonic() - started < 3


@pytest.mark.parametrize(
    "address", ["http://shop.test/keys.json", "https://u:p@shop.test/k", "ftp://x/k"]
)
def test_verify_receipt_takes_keys_only_over_plain_https(
    receipt_files, signer, monkeypatch, address
):
    import httpx2

    from rubl402 import cli

    receipt, _, write = receipt_files
    seen = _keys_site(
        monkeypatch, lambda request: httpx2.Response(200, json=signer.public_keys())
    )
    assert _verify(write(receipt), "--keys", address) == cli.EXIT_FAIL
    assert seen == []


def test_check_receipts_warns_about_a_weak_secret(journal, signer, capsys):
    """Журнал, подписанный слабым секретом, проверяется, но молчать о слабости
    нельзя: подобрав секрет, квитанции подделает кто угодно."""
    path, ledger, acc = journal
    _issue_full(ledger, signer, _charge(ledger, acc))
    ledger.close()
    assert _check(path) == 0
    assert "секрет квитанций слабый" in capsys.readouterr().out


def test_check_receipts_is_quiet_about_a_strong_secret(tmp_path, monkeypatch, capsys):
    from rubl402.ledger import Ledger
    from rubl402.receipts import ReceiptSigner

    strong = "strong test secret, not a real one 12345"
    path = str(tmp_path / "gw.db")
    ledger = Ledger(path)
    acc = ledger.create_account("h")
    register_payment(ledger, acc, "pay-1", 10000, "https://pay/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    _issue_full(ledger, ReceiptSigner(strong), _charge(ledger, acc))
    ledger.close()
    monkeypatch.setenv("RECEIPT_SECRET_KEY", strong)
    assert _check(path) == 0
    assert "слабый" not in capsys.readouterr().out


# --- списание без квитанции после падения ---------------------------------


def test_charge_left_without_receipt_is_reported_once(ledger, acc_with_10000, signer):
    first = _charge(ledger, acc_with_10000)
    _issue(ledger, signer, first)
    lost = _charge(ledger, acc_with_10000)  # процесс умер до подписи
    third = _charge(ledger, acc_with_10000)
    _issue(ledger, signer, third)
    assert ledger.note_receipt_gaps() == [lost]
    assert ledger.note_receipt_gaps() == []
    missing = [e for e in ledger.events() if e["kind"] == "receipt_missing"]
    assert len(missing) == 1
    assert f"№ {lost}" in missing[0]["text"]


def test_charges_before_receipts_were_switched_on_are_not_gaps(
    ledger, acc_with_10000, signer
):
    _charge(ledger, acc_with_10000)  # квитанции ещё не включены
    second = _charge(ledger, acc_with_10000)
    _issue(ledger, signer, second)
    assert ledger.note_receipt_gaps() == []


def test_open_and_reversed_charges_are_not_gaps(ledger, acc_with_10000, signer):
    first = _charge(ledger, acc_with_10000)
    _issue(ledger, signer, first)
    ledger.charge(acc_with_10000, 500, "search")  # ещё открыто
    undone = ledger.charge(acc_with_10000, 500, "search")
    ledger.reverse(undone)
    assert ledger.note_receipt_gaps() == []
