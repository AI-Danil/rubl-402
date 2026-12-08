"""Квитанция об оплате: три подписи (Ed25519, ML-DSA-65, ГОСТ 34.10-2012) и цепочка.

Квитанция действительна, только если верны все подписи: постквантовая защищает от
будущего взлома классических, классические — от ошибки в молодой ML-DSA.
"""

import base64
import copy
import json
import sqlite3

import pytest
from fakes import FakeUpstream
from helpers import make_settings, mcp_session, open_charges, register_payment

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
        _issue(ledger, signer, _charge(ledger, acc))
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
