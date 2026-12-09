"""Заверение журнала квитанций через календарь OpenTimestamps (сеть подменена)."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fakes import FakeUpstream, FakeYooKassa
from helpers import make_settings, register_payment

from rubl402 import anchor, cli
from rubl402.anchor import AnchorError, Stamper, anchor_once, ots_file, parse_urls
from rubl402.receipts import ReceiptSigner, body_hash, canonical

SECRET = "s" * 40
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
DAY = timedelta(days=1)
_URI = b"https://a.test"
# как отвечает календарь: дописать 16 байт, SHA-256, «ожидающее» подтверждение
PENDING = (
    b"\x00"
    + bytes.fromhex("83dfe30d2ef90c8e")
    + bytes([len(_URI) + 1, len(_URI)])
    + _URI
)
PROOF = b"\xf0\x10" + b"n" * 16 + b"\x08" + PENDING


class Calendar:
    """Календарь: помнит присланное, отвечает заданным кодом и телом."""

    def __init__(self, status=200, body=PROOF, fail=False):
        self.status, self.body, self.fail = status, body, fail
        self.seen: list[tuple[str, bytes, dict]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.seen.append((str(request.url), request.content, dict(request.headers)))
        if self.fail:
            raise httpx2.ConnectError("нет связи")
        return httpx2.Response(self.status, content=self.body)


def stamper(calendar, urls=("https://a.test",)):
    return Stamper(urls, httpx2.MockTransport(calendar))


@pytest.fixture
def paid(ledger, acc_with_10000):
    signer = ReceiptSigner(SECRET)

    def issue():
        entry = ledger.charge(acc_with_10000, 500, "search")
        assert ledger.close_charge(entry) is True
        return ledger.add_receipt(
            entry, lambda seq, prev: signer.sign({"seq": seq, "prev": prev})
        )

    return issue


@pytest.mark.parametrize(
    "raw",
    [
        "http://a.test",
        "https://",
        "ftp://a.test",
        "https://u:p@a.test",
        " , ",
        "a.test",
    ],
)
def test_only_https_calendars_are_accepted(raw):
    with pytest.raises(ValueError, match="RECEIPT_ANCHOR_URLS"):
        parse_urls("RECEIPT_ANCHOR_URLS", raw)


def test_urls_are_split_and_trimmed():
    assert parse_urls("X", " https://a.test/ ,https://b.test") == (
        "https://a.test",
        "https://b.test",
    )


async def test_only_the_hash_of_the_last_receipt_leaves_the_gateway(ledger, paid):
    paid()
    last = paid()
    calendar = Calendar()
    assert await anchor_once(ledger, stamper(calendar), NOW, DAY) == 2
    url, sent, headers = calendar.seen[0]
    assert url == "https://a.test/digest"
    assert sent == bytes.fromhex(body_hash(last["body"])) and len(sent) == 32
    assert headers["accept"] == "application/vnd.opentimestamps.v1"
    saved = ledger.last_anchor()
    assert (saved["seq"], saved["calendar"], saved["proof"]) == (2, "a.test", PROOF)


async def test_nothing_new_or_too_early_sends_nothing(ledger, paid):
    calendar = Calendar()
    assert await anchor_once(ledger, stamper(calendar), NOW, DAY) is None  # пусто
    paid()
    assert await anchor_once(ledger, stamper(calendar), NOW, DAY) == 1
    assert await anchor_once(ledger, stamper(calendar), NOW + 2 * DAY, DAY) is None
    paid()
    stored = ledger.last_anchor()["created_at"]
    assert await anchor_once(ledger, stamper(calendar), stored + DAY / 2, DAY) is None
    assert await anchor_once(ledger, stamper(calendar), stored + DAY, DAY) == 2
    assert len(calendar.seen) == 2


async def test_next_calendar_is_tried_and_bad_answers_are_refused(ledger, paid):
    paid()
    down, good = Calendar(fail=True), Calendar()

    def route(request):
        return (down if request.url.host == "a.test" else good)(request)

    both = Stamper(("https://a.test", "https://b.test"), httpx2.MockTransport(route))
    assert await anchor_once(ledger, both, NOW, DAY) == 1
    assert ledger.last_anchor()["calendar"] == "b.test"
    paid()
    # время записи заверения журнал берёт с настоящих часов, не из NOW
    later = datetime.now(UTC) + 2 * DAY
    for bad in (
        Calendar(status=500),
        Calendar(body=b""),
        Calendar(body=b"x" * (anchor.MAX_PROOF_BYTES + 1)),
        Calendar(fail=True),
    ):
        with pytest.raises(AnchorError):
            await anchor_once(ledger, stamper(bad), later, DAY)
    assert ledger.last_anchor()["seq"] == 1


# --- ответ календаря — отметка, а не любые байты ---------------------------


@pytest.mark.parametrize(
    "body",
    [
        b"<html>login page</html>",
        b"\xf0\x10" + b"n" * 16 + b"\x08",  # операции без подтверждения в конце
        PROOF[:-1],  # оборвано
        PROOF + b"\x00",  # лишний байт
        b"\x00" + b"x" * 8 + b"\x00",  # неизвестный вид подтверждения
        b"\x09" + PENDING,  # неизвестная операция
        b"\xf0\x00\x08" + PENDING,  # дописать ноль байт
        b"\x08" * 300 + PENDING,  # глубже, чем допускает формат
        b"\xf3" * 8 + PENDING,  # итог операции длиннее 4096 байт
        b"\x00" + bytes.fromhex("83dfe30d2ef90c8e") + b"\x03\x02a b",  # пробел
        b"\x00" + bytes.fromhex("0588960d73d71901") + b"\x02\x01\x01",  # хвост
    ],
)
async def test_an_answer_that_is_not_a_timestamp_is_not_a_proof(ledger, paid, body):
    paid()
    with pytest.raises(AnchorError):
        await anchor_once(ledger, stamper(Calendar(body=body)), NOW, DAY)
    assert ledger.last_anchor() is None


def test_the_proof_of_a_real_calendar_is_accepted():
    """Байты ниже — ответ alice.btc.calendar.opentimestamps.org на тестовый хэш."""
    real = bytes.fromhex(
        "f00848851ae82bc5c31608f12005e22dae06a14d4ee89168d6cff27283510042"
        "78c5bedd024a45f0152eb8002808f01039572ccb931cd03e3276f3c9f46eb7ea"
        "08f120198f9a0c3c128c5e5d583a87d5be4d26600b1591afa4f452b65411e8d8"
        "73290a08f120a642441eb0ad6da1bfe9980abac01df0ff03f7d1431fbb2d592a"
        "b09059129314"
        "08f020a0cb18768867e593583b1b6626496bdcc8e3f314aff9c183"
        "2b3530a33c1155ad08f1046b186f98f008f39e6a83a298cc930083dfe30d2ef9"
        "0c8e2e2d68747470733a2f2f616c6963652e6274632e63616c656e6461722e6f"
        "70656e74696d657374616d70732e6f7267"
    )
    anchor.check_proof(real)
    # две ветви и подтверждение в блоке Биткойна — после `ots upgrade`
    block = b"\x00" + bytes.fromhex("0588960d73d71901") + b"\x03\xa0\xc2\x1e"
    anchor.check_proof(b"\xff" + b"\x08" + block + PENDING)


async def test_garbage_from_the_first_calendar_moves_on_to_the_second(ledger, paid):
    paid()

    def route(request):
        if request.url.host == "a.test":
            return httpx2.Response(200, content=b"<html>login page</html>")
        return httpx2.Response(200, content=PROOF)

    both = Stamper(("https://a.test", "https://b.test"), httpx2.MockTransport(route))
    assert await anchor_once(ledger, both, NOW, DAY) == 1
    assert ledger.last_anchor()["calendar"] == "b.test"


class Drip(httpx2.AsyncByteStream):
    """Тело, которое отдаётся кусками с паузой; считает, сколько кусков взяли."""

    def __init__(self, chunk, count, pause=0.0):
        self.chunk, self.count, self.pause, self.taken = chunk, count, pause, 0

    async def __aiter__(self):
        for _ in range(self.count):
            await asyncio.sleep(self.pause)
            self.taken += 1
            yield self.chunk


async def test_a_dripping_calendar_does_not_hang_the_anchoring(
    ledger, paid, monkeypatch
):
    """Каждый байт приходит быстрее, чем срок одного чтения, а всё тело — никогда."""
    paid()
    monkeypatch.setattr(anchor, "CALENDAR_DEADLINE_S", 0.2)
    body = Drip(b"\xf2", 10_000, pause=0.05)
    slow = Stamper(
        ("https://a.test",),
        httpx2.MockTransport(lambda request: httpx2.Response(200, stream=body)),
    )
    started = asyncio.get_running_loop().time()
    with pytest.raises(AnchorError):
        await anchor_once(ledger, slow, NOW, DAY)
    assert asyncio.get_running_loop().time() - started < 2
    assert ledger.last_anchor() is None


async def test_an_oversized_answer_is_dropped_without_reading_it_all(ledger, paid):
    paid()
    body = Drip(b"x" * 4096, 12_000)  # около 50 МБ
    huge = Stamper(
        ("https://a.test",),
        httpx2.MockTransport(lambda request: httpx2.Response(200, stream=body)),
    )
    with pytest.raises(AnchorError):
        await anchor_once(ledger, huge, NOW, DAY)
    assert body.taken <= anchor.MAX_PROOF_BYTES // 4096 + 2


@pytest.mark.parametrize("limit,deadline", [(0, 1.0), (-1, 1.0), (10, 0), (10, -5)])
async def test_zero_limit_or_deadline_is_not_unlimited(limit, deadline):
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(Calendar())) as http:
        with pytest.raises(ValueError):
            await anchor.fetch_limited(
                http, "GET", "https://a.test", limit=limit, deadline=deadline
            )


async def test_anchors_are_append_only(ledger, paid):
    import sqlite3

    paid()
    await anchor_once(ledger, stamper(Calendar()), NOW, DAY)
    for sql in ("UPDATE anchors SET hash = 'x'", "DELETE FROM anchors"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger._db.execute(sql)


def test_ots_file_has_the_standard_header():
    digest = bytes(range(32))
    blob = ots_file(digest, PROOF)
    assert blob.startswith(b"\x00OpenTimestamps\x00\x00Proof\x00")
    assert blob[-len(PROOF) - 34 :] == b"\x01\x08" + digest + PROOF
    with pytest.raises(ValueError):
        ots_file(b"short", PROOF)


async def test_failed_calendar_is_an_event_not_a_crash(ledger, paid):
    from rubl402.app import anchor_tick

    paid()
    wall = lambda: datetime.now(UTC)
    await anchor_tick(ledger, stamper(Calendar(fail=True)), wall, 86400.0)
    await anchor_tick(ledger, stamper(Calendar(fail=True)), wall, 86400.0)
    await anchor_tick(ledger, stamper(Calendar()), wall, 86400.0)
    kinds = [e["kind"] for e in ledger.events()]
    assert kinds.count("anchor_failed") == 1 and kinds.count("receipts_anchored") == 1


def test_anchoring_without_receipts_stops_the_start(tmp_path):
    from rubl402.app import build_app

    settings = make_settings(tmp_path, receipt_anchor_urls="https://a.test")
    with pytest.raises(ValueError, match="RECEIPT_SECRET_KEY"):
        build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())
    settings = make_settings(
        tmp_path, receipt_secret_key=SECRET, receipt_anchor_urls="http://a.test"
    )
    with pytest.raises(ValueError, match="RECEIPT_ANCHOR_URLS"):
        build_app(settings, yookassa=FakeYooKassa(), upstream=FakeUpstream())


async def test_export_writes_the_receipt_and_its_proof(tmp_path, monkeypatch, capsys):
    from rubl402.ledger import Ledger

    path = str(tmp_path / "gw.db")
    out = tmp_path / "out"
    assert cli.main(["export-anchor", "--db", path, "--out", str(out)]) == cli.EXIT_FAIL
    ledger = Ledger(path)
    acc = ledger.create_account("h")
    register_payment(ledger, acc, "pay-1", 10000, "https://pay/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    entry = ledger.charge(acc, 500, "search")
    ledger.close_charge(entry)
    receipt = ledger.add_receipt(
        entry, lambda seq, prev: ReceiptSigner(SECRET).sign({"seq": seq, "prev": prev})
    )
    ledger.close()
    assert cli.main(["export-anchor", "--db", path, "--out", str(out)]) == cli.EXIT_FAIL
    assert "не заверялся" in capsys.readouterr().err
    ledger = Ledger(path)
    await anchor_once(ledger, stamper(Calendar()), NOW, DAY)
    ledger.close()
    assert cli.main(["export-anchor", "--db", path, "--out", str(out)]) == 0
    body = (out / "receipt-1.json").read_bytes()
    assert body == canonical(receipt["body"])
    assert (out / "receipt-1.json.ots").read_bytes() == ots_file(
        bytes.fromhex(body_hash(receipt["body"])), PROOF
    )
    assert "ots verify" in capsys.readouterr().out


# --- фоновый цикл ----------------------------------------------------------


class _Stop(BaseException):
    """Останавливает цикл из подставного sleep, не притворяясь сбоем круга."""


def _sleeper(pauses, rounds):
    async def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) >= rounds:
            raise _Stop

    return sleep


class LockedLedger:
    """Журнал, у которого на время «заперта» база: каждый вызов падает."""

    def __init__(self, ledger):
        self._ledger, self.locked = ledger, True

    def __getattr__(self, name):
        import sqlite3

        if self.locked:
            raise sqlite3.OperationalError("database is locked")
        return getattr(self._ledger, name)


@pytest.mark.parametrize("calendar_down", [True, False])
async def test_the_loop_survives_a_locked_database(ledger, paid, calendar_down):
    """Запертая база в любом месте круга — запись в лог и следующий круг."""
    from rubl402.app import _anchor_loop

    paid()
    shaky = LockedLedger(ledger)
    pauses = []

    async def sleep(seconds):
        pauses.append(seconds)
        shaky.locked = False  # ко второму кругу база освободилась
        if len(pauses) >= 2:
            raise _Stop

    calendar = Calendar(fail=calendar_down)
    with pytest.raises(_Stop):
        await _anchor_loop(
            shaky, stamper(calendar), lambda: datetime.now(UTC), 86400.0, sleep=sleep
        )
    assert len(pauses) == 2  # цикл дожил до второго круга
    assert (ledger.last_anchor() is None) is calendar_down


async def test_tick_survives_a_database_locked_while_reporting(ledger, paid):
    """Календарь упал, а запись события об этом упёрлась в запертую базу."""
    import sqlite3

    from rubl402.app import anchor_tick

    paid()

    class NoEvents:
        def __getattr__(self, name):
            if name in ("last_event_at", "add_event"):
                raise sqlite3.OperationalError("database is locked")
            return getattr(ledger, name)

    wall = lambda: datetime.now(UTC)
    assert (
        await anchor_tick(NoEvents(), stamper(Calendar(fail=True)), wall, 86400.0)
        is False
    )
    # заверение записано, событие о нём — нет: такт всё равно успешен
    assert await anchor_tick(NoEvents(), stamper(Calendar()), wall, 86400.0) is True
    assert ledger.last_anchor()["seq"] == 1


async def test_cancellation_still_stops_the_loop(ledger, paid):
    from rubl402.app import _anchor_loop

    paid()
    task = asyncio.create_task(
        _anchor_loop(ledger, stamper(Calendar()), lambda: datetime.now(UTC), 86400.0)
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("interval", [0.001, 0.0, -5.0, 1.0, 86400.0, float("nan")])
async def test_a_failed_round_is_followed_by_a_real_pause(ledger, paid, interval):
    """Недоступный календарь не опрашивается чаще раза в минуту, какой бы
    интервал ни стоял в настройках."""
    from rubl402 import app

    paid()
    pauses = []
    calendar = Calendar(fail=True)
    with pytest.raises(_Stop):
        await app._anchor_loop(
            ledger,
            stamper(calendar),
            lambda: datetime.now(UTC),
            interval,
            sleep=_sleeper(pauses, 3),
        )
    assert len(calendar.seen) <= 3
    assert all(pause >= app.ANCHOR_RETRY_MIN_S >= 60 for pause in pauses)


async def test_a_tiny_interval_never_spins_the_loop(ledger, paid):
    from rubl402 import app

    paid()
    pauses = []
    with pytest.raises(_Stop):
        await app._anchor_loop(
            ledger,
            stamper(Calendar()),
            lambda: datetime.now(UTC),
            0.0,
            sleep=_sleeper(pauses, 3),
        )
    assert all(pause >= 1 for pause in pauses)


async def test_audit_loop_survives_a_locked_database():
    """Сверка упала, и запись об этом упёрлась в запертую базу: цикл жив."""
    import sqlite3

    from rubl402.app import _audit_loop

    class Events:
        def add_event(self, *args):
            raise sqlite3.OperationalError("database is locked")

        enqueue_notice = add_event

    class Auditor:
        ledger = Events()
        runs = 0

        async def run_once(self):
            self.runs += 1
            raise RuntimeError("сбой сверки")

        async def daily_report(self):
            raise sqlite3.OperationalError("database is locked")

    auditor, pauses = Auditor(), []
    with pytest.raises(_Stop):
        await _audit_loop(auditor, 300.0, sleep=_sleeper(pauses, 3))
    assert auditor.runs == 2


# --- выгрузка заверений ----------------------------------------------------


@pytest.fixture
def anchored(tmp_path):
    """База с пятью квитанциями; заверены вторая и пятая."""
    from rubl402.ledger import Ledger

    path = str(tmp_path / "gw.db")
    ledger = Ledger(path)
    acc = ledger.create_account("h")
    register_payment(ledger, acc, "pay-1", 10000, "https://pay/1")
    assert ledger.credit_payment("pay-1", 10000) is True
    signer = ReceiptSigner(SECRET)
    issued = []
    for number in range(1, 6):
        entry = ledger.charge(acc, 500, "search")
        ledger.close_charge(entry)
        issued.append(
            ledger.add_receipt(
                entry, lambda seq, prev: signer.sign({"seq": seq, "prev": prev})
            )
        )
        if number in (2, 5):
            seq, digest = ledger.receipt_head()
            ledger.add_anchor(seq, digest, "a.test", PROOF)
    ledger.close()
    return path, issued, tmp_path / "out"


def _export(path, out, *extra):
    return cli.main(["export-anchor", "--db", path, "--out", str(out), *extra])


def _pair_is_sound(out, seq):
    """sha256 файла квитанции — тот самый хэш, что записан в файле .ots."""
    import hashlib

    body = (out / f"receipt-{seq}.json").read_bytes()
    proof = (out / f"receipt-{seq}.json.ots").read_bytes()
    return proof == ots_file(hashlib.sha256(body).digest(), PROOF)


def _edit(path, *statements):
    import sqlite3

    db = sqlite3.connect(path)
    try:
        for sql in statements:
            db.execute(sql)
        db.commit()
    finally:
        db.close()


def test_export_takes_the_last_anchor_by_default(anchored):
    path, _, out = anchored
    assert _export(path, out) == 0
    assert sorted(f.name for f in out.iterdir()) == [
        "receipt-5.json",
        "receipt-5.json.ots",
    ]
    assert _pair_is_sound(out, 5)


def test_export_of_one_anchor_by_number_and_of_all(anchored, capsys):
    path, issued, out = anchored
    assert _export(path, out, "--seq", "2") == 0
    assert [f.name for f in sorted(out.iterdir())] == [
        "receipt-2.json",
        "receipt-2.json.ots",
    ]
    assert (out / "receipt-2.json").read_bytes() == canonical(issued[1]["body"])
    assert _export(path, out, "--all") == 0
    assert _pair_is_sound(out, 2) and _pair_is_sound(out, 5)
    assert len(list(out.iterdir())) == 4


@pytest.mark.parametrize("seq", ["3", "6", "0", "-1", "99999999999999999999"])
def test_export_of_a_receipt_that_was_not_anchored_fails(anchored, capsys, seq):
    path, _, out = anchored
    assert _export(path, out, "--seq", seq) == cli.EXIT_FAIL
    assert not out.exists() or not list(out.iterdir())
    assert "не заверялся" not in capsys.readouterr().err


def test_seq_and_all_do_not_go_together(anchored):
    path, _, out = anchored
    with pytest.raises(SystemExit):
        _export(path, out, "--all", "--seq", "2")


def test_export_after_the_tail_was_cut_says_so(anchored, capsys):
    """Квитанция удалена в обход шлюза: заверение есть, и команда не говорит,
    будто журнал не заверялся."""
    path, _, out = anchored
    _edit(
        path, "DROP TRIGGER receipts_no_delete", "DELETE FROM receipts WHERE seq >= 4"
    )
    assert _export(path, out) == cli.EXIT_FAIL
    err = capsys.readouterr().err
    assert "заверение есть" in err.lower() and "№ 5" in err and "отсутствует" in err
    assert "не заверялся" not in err
    assert not out.exists() or not list(out.iterdir())
    # заверение по уцелевшей квитанции выгружается
    assert _export(path, out, "--seq", "2") == 0 and _pair_is_sound(out, 2)
    # а «все» — отказ целиком: половина без оговорки выглядела бы как всё
    everything = out.parent / "all"
    assert _export(path, everything, "--all") == cli.EXIT_FAIL
    assert not everything.exists() or not list(everything.iterdir())


def test_export_of_a_rewritten_receipt_is_refused(anchored, capsys):
    """Пара, где хэш файла квитанции не равен хэшу в .ots, проверку не пройдёт
    никогда: выгружать её с кодом 0 — обман."""
    path, _, out = anchored
    _edit(
        path,
        "DROP TRIGGER receipts_no_update",
        'UPDATE receipts SET receipt = replace(receipt, \'"seq": 5\', \'"seq": 5, '
        '"note": 1\') WHERE seq = 5',
    )
    assert _export(path, out) == cli.EXIT_FAIL
    err = capsys.readouterr().err
    assert "№ 5" in err and "изменена" in err
    assert not out.exists() or not list(out.iterdir())
