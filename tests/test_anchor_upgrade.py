"""Дозаверение: полное доказательство от календаря после записи в блок (сеть
подменена). Шлюз не проверяет блок сам — он сохраняет то, что сообщил календарь,
и проверку оставляет `ots verify` у проверяющего."""

import hashlib
import sqlite3
from datetime import timedelta

import httpx2
import pytest
from helpers import register_payment

from rubl402 import anchor, cli
from rubl402.anchor import Stamper, ots_file, upgrade_pending
from rubl402.receipts import ReceiptSigner

SECRET = "s" * 40
TAG_PENDING = bytes.fromhex("83dfe30d2ef90c8e")
TAG_BITCOIN = bytes.fromhex("0588960d73d71901")
TAG_LITECOIN = bytes.fromhex("06869a0d73d71b45")
HEIGHT = 925_000
LATER = timedelta(hours=2)


def varuint(value: int) -> bytes:
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def attestation(tag: bytes, payload: bytes) -> bytes:
    return b"\x00" + tag + varuint(len(payload)) + payload


def pending(uri: bytes = b"https://a.test") -> bytes:
    return attestation(TAG_PENDING, varuint(len(uri)) + uri)


def block(height: int = HEIGHT, tag: bytes = TAG_BITCOIN) -> bytes:
    return attestation(tag, varuint(height))


# как отвечает календарь на POST /digest: дописать 16 байт, SHA-256, «ожидаю»
PREFIX = b"\xf0\x10" + b"n" * 16 + b"\x08"
PROOF = PREFIX + pending()
# ответ на GET /timestamp: приписать 4 байта, SHA-256, блок Bitcoin
ANSWER = b"\xf1\x04abcd\x08" + block()


def commitment_of(digest: bytes) -> bytes:
    return hashlib.sha256(digest + b"n" * 16).digest()


class Calendar:
    """Календарь дозаверения: помнит запросы, отвечает заданным кодом и телом."""

    def __init__(self, status=200, body=ANSWER, fail=False):
        self.status, self.body, self.fail = status, body, fail
        self.seen: list[tuple[str, str]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append((request.method, str(request.url)))
        if self.fail:
            raise httpx2.ConnectError("нет связи")
        return httpx2.Response(self.status, content=self.body)


def stamper(calendar, urls=("https://a.test",)):
    return Stamper(urls, httpx2.MockTransport(calendar))


@pytest.fixture
def anchored(ledger, acc_with_10000):
    """Квитанция и сохранённое ожидающее заверение; возвращает (хэш, время)."""
    signer = ReceiptSigner(SECRET)

    def make(proof=PROOF, calendar="a.test"):
        entry = ledger.charge(acc_with_10000, 500, "search")
        assert ledger.close_charge(entry) is True
        ledger.add_receipt(
            entry, lambda seq, prev: signer.sign({"seq": seq, "prev": prev})
        )
        seq, digest = ledger.receipt_head()
        ledger.add_anchor(seq, digest, calendar, proof)
        return bytes.fromhex(digest), ledger.last_anchor()["created_at"]

    return make


async def test_the_commitment_is_asked_from_the_configured_calendar(ledger, anchored):
    digest, at = anchored()
    calendar = Calendar()
    done, failed = await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert (done, failed) == ([(1, HEIGHT)], False)
    assert calendar.seen == [
        ("GET", f"https://a.test/timestamp/{commitment_of(digest).hex()}")
    ]
    saved = ledger.anchors()[0]
    assert saved["block"] == HEIGHT
    # старое ожидающее подтверждение остаётся, ответ календаря — ветвью рядом
    assert saved["full_proof"] == PREFIX + b"\xff" + ANSWER + pending()
    assert saved["proof"] == PROOF  # исходная запись не тронута
    anchor.check_proof(saved["full_proof"])


async def test_the_address_inside_the_proof_is_not_followed(ledger, anchored):
    """Адрес в ожидающем подтверждении пишет календарь, это чужие данные."""
    _, at = anchored(proof=PREFIX + pending(b"https://evil.test"))
    calendar = Calendar()
    await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert calendar.seen[0][1].startswith("https://a.test/")


async def test_a_calendar_missing_from_the_settings_is_not_asked(ledger, anchored):
    _, at = anchored(calendar="gone.test")
    calendar = Calendar()
    done, failed = await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert (done, failed, calendar.seen) == ([], False, [])
    assert ledger.anchors()[0]["block"] is None


@pytest.mark.parametrize(
    "ops,expected",
    [
        (b"\xf1\x02ab", lambda d: b"ab" + d),
        (b"\x02", lambda d: hashlib.sha1(d).digest()),
        (b"\x03", lambda d: hashlib.new("ripemd160", d).digest()),
        (b"\xf2", lambda d: d[::-1]),
        (b"\xf3", lambda d: d.hex().encode()),
    ],
)
async def test_each_operation_is_executed_on_the_hash(ledger, anchored, ops, expected):
    digest, at = anchored(proof=ops + pending())
    calendar = Calendar()
    await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert calendar.seen[0][1].endswith(f"/timestamp/{expected(digest).hex()}")


@pytest.mark.parametrize(
    "proof",
    [
        b"\x67" + pending(),  # keccak256: hashlib его не даёт (sha3_256 — не он)
        b"proof",  # сохранённая до починки заглушка
        b"<html>login page</html>",
        PREFIX + block(),  # ожидающего подтверждения нет — спрашивать нечего
        b"\xff" + pending() + PREFIX + pending(),  # два — неясно, какое спрашивать
    ],
)
async def test_a_record_that_cannot_be_upgraded_sends_nothing(ledger, anchored, proof):
    _, at = anchored(proof=proof)
    calendar = Calendar()
    done, _ = await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert done == [] and calendar.seen == []
    assert ledger.anchors()[0]["block"] is None


def test_keccak_is_refused_with_a_clear_error():
    with pytest.raises(ValueError, match="keccak256"):
        anchor._walk(bytes(32), b"\x67" + pending())


async def test_not_ready_is_a_normal_state(ledger, anchored):
    _, at = anchored()
    calendar = Calendar(status=404, body=b"Pending confirmation in Bitcoin blockchain")
    done, failed = await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert (done, failed) == ([], False)
    assert ledger.anchors()[0]["block"] is None
    assert ledger.events() == []


@pytest.mark.parametrize(
    "body",
    [
        pending(),  # всё ещё ожидание, но кодом 200
        b"\x08" + block(tag=TAG_LITECOIN),  # не Bitcoin
        b"\x08" + attestation(TAG_BITCOIN, b""),  # высоты нет
        ANSWER + b"\x00",  # лишний байт
        ANSWER[:-1],  # оборвано
        b"<html>login page</html>",
        b"\x67" + block(),  # keccak в ответе
        b"\x09" + block(),  # неизвестная операция
        b"\x08" * 300 + block(),  # глубже, чем допускает формат
        b"",
    ],
)
async def test_an_answer_without_a_bitcoin_block_is_not_saved(ledger, anchored, body):
    _, at = anchored()
    done, failed = await upgrade_pending(
        ledger, stamper(Calendar(body=body)), at + LATER
    )
    assert (done, failed) == ([], True)
    assert ledger.anchors()[0]["block"] is None


async def test_an_oversized_answer_is_refused(ledger, anchored):
    _, at = anchored()
    body = b"\xf0\x01a" * (anchor.MAX_PROOF_BYTES // 3 + 1) + block()
    done, failed = await upgrade_pending(
        ledger, stamper(Calendar(body=body)), at + LATER
    )
    assert (done, failed) == ([], True)


async def test_one_request_per_record_per_pass_and_none_after(ledger, anchored):
    anchored()
    _, at = anchored()
    calendar = Calendar(status=404)
    await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert len(calendar.seen) == 2
    calendar.status = 200
    done, _ = await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert [seq for seq, _ in done] == [1, 2]
    await upgrade_pending(ledger, stamper(calendar), at + LATER)
    assert len(calendar.seen) == 4  # подтверждённые больше не спрашиваются


async def test_too_fresh_and_too_old_records_are_not_asked(ledger, anchored):
    _, at = anchored()
    calendar = Calendar()
    await upgrade_pending(ledger, stamper(calendar), at + timedelta(minutes=5))
    await upgrade_pending(ledger, stamper(calendar), at + timedelta(days=31))
    assert calendar.seen == []


async def test_a_network_failure_on_one_record_does_not_skip_the_next(ledger, anchored):
    anchored(calendar="b.test")
    _, at = anchored()

    def route(request):
        if request.url.host == "b.test":
            raise httpx2.ConnectError("нет связи")
        return httpx2.Response(200, content=ANSWER)

    both = Stamper(("https://a.test", "https://b.test"), httpx2.MockTransport(route))
    done, failed = await upgrade_pending(ledger, both, at + LATER)
    assert ([seq for seq, _ in done], failed) == ([2], True)


async def test_upgrades_are_append_only(ledger, anchored):
    _, at = anchored()
    await upgrade_pending(ledger, stamper(Calendar()), at + LATER)
    for sql in ("UPDATE anchor_upgrades SET height = 1", "DELETE FROM anchor_upgrades"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger._db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):
        ledger.add_anchor_upgrade(1, 5, ANSWER)  # второе дозаверение той же записи


def test_an_old_database_file_gets_the_new_table(tmp_path):
    from rubl402.ledger import Ledger

    path = str(tmp_path / "old.db")
    Ledger(path).close()
    db = sqlite3.connect(path)
    db.execute("DROP TABLE anchor_upgrades")
    db.commit()
    db.close()
    ledger = Ledger(path)
    try:
        assert ledger.anchors() == []
    finally:
        ledger.close()


# --- фоновый цикл ----------------------------------------------------------


async def test_the_tick_upgrades_and_reports_the_block(ledger, anchored):
    from rubl402.app import anchor_tick

    _, at = anchored()
    calendar = Calendar()
    assert await anchor_tick(ledger, stamper(calendar), lambda: at + LATER, 86400.0)
    assert ledger.anchors()[0]["block"] == HEIGHT
    texts = [e["text"] for e in ledger.events() if e["kind"] == "anchor_confirmed"]
    assert texts and f"блок № {HEIGHT}" in texts[0] and "календарь" in texts[0]


async def test_not_ready_in_the_tick_is_silent_and_not_a_failure(ledger, anchored):
    from rubl402.app import anchor_tick

    _, at = anchored()
    calendar = Calendar(status=404)
    ok = await anchor_tick(ledger, stamper(calendar), lambda: at + LATER, 86400.0)
    assert ok is True and ledger.events() == []


async def test_a_failed_upgrade_brings_the_retry_pause(ledger, anchored):
    from rubl402 import app

    _, at = anchored()
    pauses = []

    class _Stop(BaseException):
        pass

    async def sleep(seconds):
        pauses.append(seconds)
        raise _Stop

    with pytest.raises(_Stop):
        await app._anchor_loop(
            ledger,
            stamper(Calendar(fail=True)),
            lambda: at + LATER,
            86400.0,
            sleep=sleep,
        )
    assert pauses[0] >= app.ANCHOR_RETRY_MIN_S


async def test_a_locked_database_during_upgrade_does_not_stop_the_tick(
    ledger, anchored
):
    from rubl402.app import anchor_tick

    _, at = anchored()

    class Locked:
        def __getattr__(self, name):
            if name == "add_anchor_upgrade":
                raise sqlite3.OperationalError("database is locked")
            return getattr(ledger, name)

    ok = await anchor_tick(Locked(), stamper(Calendar()), lambda: at + LATER, 86400.0)
    assert ok is False and ledger.anchors()[0]["block"] is None


# --- выгрузка и проверка ---------------------------------------------------


@pytest.fixture
def journal(tmp_path, monkeypatch):
    """Файл базы с тремя квитанциями; заверены первая и третья."""
    from rubl402.ledger import Ledger

    path = str(tmp_path / "gw.db")
    ledger = Ledger(path)
    acc = ledger.create_account("h")
    register_payment(ledger, acc, "pay-1", 10000, "https://pay/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    signer, tag = ReceiptSigner(SECRET), ledger.gateway_tag()
    for number in range(1, 4):
        entry = ledger.charge(acc, 500, "search")
        ledger.close_charge(entry)
        # поля, по которым check-receipts сверяет квитанцию с журналом списаний
        body = {"v": 1, "gateway": tag, "entry": entry, "amount_kopecks": 500}
        ledger.add_receipt(
            entry,
            lambda seq, prev, body=body: signer.sign(
                {**body, "seq": seq, "prev": prev}
            ),
        )
        if number in (1, 3):
            seq, digest = ledger.receipt_head()
            ledger.add_anchor(seq, digest, "a.test", PROOF)
    monkeypatch.setenv("RECEIPT_SECRET_KEY", SECRET)
    yield path, ledger
    ledger.close()


async def _confirm_first(ledger):
    first = ledger.anchors()[0]
    wanted = commitment_of(bytes.fromhex(first["hash"])).hex()

    def only_first(request):
        if request.url.path.endswith(wanted):
            return httpx2.Response(200, content=ANSWER)
        return httpx2.Response(404)

    await upgrade_pending(
        ledger,
        Stamper(("https://a.test",), httpx2.MockTransport(only_first)),
        first["created_at"] + LATER,
    )
    assert [a["block"] for a in ledger.anchors()] == [HEIGHT, None]


async def test_export_writes_the_full_proof_and_the_block(journal, tmp_path, capsys):
    path, ledger = journal
    await _confirm_first(ledger)
    first = ledger.anchors()[0]
    out = tmp_path / "out"
    assert cli.main(["export-anchor", "--db", path, "--out", str(out), "--all"]) == 0
    assert (out / "receipt-1.json.ots").read_bytes() == ots_file(
        bytes.fromhex(first["hash"]), first["full_proof"]
    )
    assert (out / "receipt-3.json.ots").read_bytes() == ots_file(
        bytes.fromhex(ledger.anchors()[1]["hash"]), PROOF
    )
    text = capsys.readouterr().out
    assert f"блок Bitcoin № {HEIGHT}" in text
    # совет дозаверить — только про неподтверждённую
    assert text.count("ots upgrade") == 1
    assert "гарантир" not in text.lower()


async def test_export_of_a_confirmed_anchor_alone_gives_no_upgrade_advice(
    journal, tmp_path, capsys
):
    path, ledger = journal
    await _confirm_first(ledger)
    out = tmp_path / "out"
    assert (
        cli.main(["export-anchor", "--db", path, "--out", str(out), "--seq", "1"]) == 0
    )
    text = capsys.readouterr().out
    assert "ots upgrade" not in text and f"№ {HEIGHT}" in text


async def test_check_counts_confirmed_and_waiting(journal, capsys):
    path, ledger = journal
    await _confirm_first(ledger)
    ledger.close()
    assert cli.main(["check-receipts", "--db", path]) == 0
    out = capsys.readouterr().out
    assert "подтверждено блоком: 1" in out and "ждут подтверждения: 1" in out
    assert "не является отметкой" not in out


def _plant_stub(path, seq):
    """Заверение-заглушка, как его сохраняли до проверки ответа календаря."""
    db = sqlite3.connect(path)
    try:
        digest = db.execute(
            "SELECT hash FROM receipts WHERE seq = ?", (seq,)
        ).fetchone()
        db.execute(
            "INSERT INTO anchors(seq, hash, calendar, proof, created_at) "
            "VALUES (?, ?, 'old.test', ?, '2026-12-01T00:00:00+00:00')",
            (seq, digest[0], b"<html>login page</html>"),
        )
        db.commit()
    finally:
        db.close()


def test_a_stub_anchor_is_a_warning_not_a_failure(journal, capsys):
    path, ledger = journal
    ledger.close()
    _plant_stub(path, 2)
    assert cli.main(["check-receipts", "--db", path]) == 0
    out = capsys.readouterr().out
    assert "заверение № 2 от календаря old.test не является отметкой" in out
    assert "годных: 2" in out and "Заверений: 3" in out


def test_a_stub_anchor_still_catches_a_rewritten_receipt(journal, capsys):
    """Негодная отметка не отменяет сверку хэша: заверенный хэш остаётся уликой."""
    path, ledger = journal
    ledger.close()
    _plant_stub(path, 2)
    db = sqlite3.connect(path)
    db.execute("DROP TRIGGER anchors_no_update")
    db.execute("UPDATE anchors SET hash = ? WHERE seq = 2", ("0" * 64,))
    db.commit()
    db.close()
    assert cli.main(["check-receipts", "--db", path]) == cli.EXIT_FAIL
    assert "№ 2" in capsys.readouterr().err


def test_a_broken_full_proof_is_a_warning_and_counts_as_waiting(journal, capsys):
    path, ledger = journal
    ledger.add_anchor_upgrade(1, HEIGHT, b"garbage")
    ledger.close()
    assert cli.main(["check-receipts", "--db", path]) == 0
    out = capsys.readouterr().out
    assert "полное доказательство заверения № 1" in out
    assert "подтверждено блоком: 0" in out and "ждут подтверждения: 2" in out


# --- находки внешней проверки ----------------------------------------------


async def test_a_block_over_a_message_that_is_not_32_bytes_is_refused(ledger, anchored):
    """Корень Меркла в Bitcoin — 32 байта: подтверждение над 20 байтами не
    проверит ни один клиент, и засчитывать его нельзя."""
    anchored()
    calendar = Calendar(body=b"\x03" + block())  # ripemd160 → 20 байт
    done, failed = await upgrade_pending(
        ledger, stamper(calendar), ledger.last_anchor()["created_at"] + LATER
    )
    assert done == [] and failed is True
    assert ledger.anchors()[0]["block"] is None


def test_the_same_operation_twice_in_one_node_is_not_a_proof():
    twice = b"\xff\x08" + pending() + b"\x08" + block()
    with pytest.raises(ValueError):
        anchor.check_proof(twice)


async def test_second_address_of_the_same_host_is_asked_when_the_first_says_404(
    ledger, anchored
):
    anchored()

    class Two(Calendar):
        def __call__(self, request):
            self.seen.append((request.method, str(request.url)))
            if "/two/" in str(request.url):
                return httpx2.Response(200, content=ANSWER)
            return httpx2.Response(404)

    calendar = Two()
    urls = ("https://a.test/one", "https://a.test/two")
    done, failed = await upgrade_pending(
        ledger, stamper(calendar, urls), ledger.last_anchor()["created_at"] + LATER
    )
    assert [h for _, h in done] == [HEIGHT] and failed is False
    assert len(calendar.seen) == 2


async def test_a_failed_new_anchor_does_not_stop_upgrades_of_old_ones(ledger, anchored):
    from rubl402 import app as app_module

    _, at = anchored()

    class Half(Calendar):
        def __call__(self, request):
            if request.method == "POST":
                return httpx2.Response(500)
            return httpx2.Response(200, content=ANSWER)

    # новая квитанция после заверения: такт попробует заверить её и не сможет
    signer = ReceiptSigner(SECRET)
    account = ledger.accounts()[0]["id"] if hasattr(ledger, "accounts") else 1
    entry = ledger.charge(account, 500, "search")
    ledger.close_charge(entry)
    ledger.add_receipt(entry, lambda seq, prev: signer.sign({"seq": seq, "prev": prev}))
    ok = await app_module.anchor_tick(ledger, stamper(Half()), lambda: at + LATER, 60)
    assert ok is False
    assert ledger.anchors()[0]["block"] == HEIGHT
