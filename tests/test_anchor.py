"""Заверение журнала квитанций через календарь OpenTimestamps (сеть подменена)."""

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
PROOF = b"\xf0\x10" + b"n" * 16 + b"\x08"  # похоже на ответ календаря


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
    later = NOW + 2 * DAY
    for bad in (
        Calendar(status=500),
        Calendar(body=b""),
        Calendar(body=b"x" * (anchor.MAX_PROOF_BYTES + 1)),
        Calendar(fail=True),
    ):
        with pytest.raises(AnchorError):
            await anchor_once(ledger, stamper(bad), later, DAY)
    assert ledger.last_anchor()["seq"] == 1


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
