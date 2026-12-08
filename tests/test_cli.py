import pytest

from rubl402.cli import main
from rubl402.ledger import Ledger


@pytest.mark.parametrize(
    "public,expected",
    [("", "http://127.0.0.1:8010/mcp"), ("example.test", "https://example.test/mcp")],
)
def test_serve_advertises_bind_port(tmp_path, monkeypatch, public, expected):
    import asyncio

    import httpx2
    import uvicorn
    from helpers import make_settings

    from rubl402 import cli

    settings = make_settings(tmp_path, public_host=public)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)

    def run(app, **kw):
        async def check():
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app), base_url="http://localhost"
            ) as client:
                assert expected in (await client.post("/keys")).text

        try:
            asyncio.run(check())
        finally:
            app.state.ledger.close()

    monkeypatch.setattr(uvicorn, "run", run)
    assert main(["serve", "--port", "8010"]) == 0


@pytest.mark.parametrize("code", [401, 404, None])
def test_bot_preflight_checks_credentials_without_sending(tmp_path, monkeypatch, code):
    from helpers import make_settings

    from rubl402 import cli
    from rubl402.notify import TelegramError

    settings = make_settings(tmp_path, telegram_token="tok", telegram_chat_id="42")
    monkeypatch.setattr(cli, "load_settings", lambda: settings)

    async def unavailable(self):
        raise TelegramError(code)

    monkeypatch.setattr(cli.TelegramNotifier, "probe", unavailable)
    if code is None:
        import uvicorn

        def run(app, **kw):
            app.state.ledger.close()

        monkeypatch.setattr(uvicorn, "run", run)
    assert main(["serve"]) == (0 if code is None else 2)


def test_owner_decisions(tmp_path, monkeypatch):
    db = str(tmp_path / "owner.db")
    monkeypatch.setenv("DB_PATH", db)
    ledger = Ledger(db)
    try:
        acc = ledger.create_account("h")
        aid = ledger.create_approval(
            "compensation", {"account_id": acc, "amount": 123, "reason": "сбой"}
        )
        assert main(["approve", str(aid)]) == 0
        assert main(["approve", str(aid)]) == 0
        assert main(["reject", str(aid)]) == 1
        assert main(["approve", "9" * 20]) == 1
        assert ledger.balance(acc) == 123
    finally:
        ledger.close()


async def test_release_payment_then_late_credit(tmp_path, monkeypatch, yk):
    from helpers import make_cashier

    from rubl402.settlement import check_row

    db = str(tmp_path / "release.db")
    monkeypatch.setenv("DB_PATH", db)
    ledger = Ledger(db)
    try:
        acc = ledger.create_account("h")
        invoice = await make_cashier(ledger, yk, topup_mode="invoice").create_topup(
            acc, "p100"
        )
        assert main(["release-payment", invoice.payment_id]) == 0
        assert main(["release-payment", invoice.payment_id]) == 1
        yk.pay_invoice(invoice.payment_id)
        assert (
            await check_row(ledger, yk, ledger.payment(invoice.payment_id), alarm=False)
            == "credited"
        )
        assert ledger.balance(acc) == 10000
    finally:
        ledger.close()


def test_release_local_intent_only_after_expiry(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    db = str(tmp_path / "intent.db")
    monkeypatch.setenv("DB_PATH", db)
    ledger = Ledger(db)
    try:
        acc = ledger.create_account("h")
        row = ledger.reserve_payment(acc, 100)
        command = [
            "release-payment",
            "--intent-id",
            str(row),
            "--reason",
            "Проверка магазина",
        ]
        assert main(command) == 1
        ledger._db.execute(
            "UPDATE payments SET created_at=? WHERE row_id=?",
            ((datetime.now(UTC) - timedelta(hours=2)).isoformat(), row),
        )
        assert main(command) == 0 and main(command) == 1
        assert ledger.open_payment(acc) is None and ledger.balance(acc) == 0
        assert any("Проверка магазина" in e["text"] for e in ledger.events())
    finally:
        ledger.close()


# --- пометка «настоящие деньги» и настройки заверения ---


def _served_with(monkeypatch, settings):
    """Запускает serve с подменой сборки и возвращает то, что передано в build_app."""
    import uvicorn

    import rubl402.app
    from rubl402 import cli

    seen = {}

    def build(settings, **kwargs):
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(rubl402.app, "build_app", build)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    assert main(["serve"]) == 0
    return seen


def test_serve_marks_receipts_as_real_money(tmp_path, monkeypatch):
    from helpers import make_settings

    assert _served_with(monkeypatch, make_settings(tmp_path))["livemode"] is True


def test_serve_with_prodamus_demo_mode_is_not_real_money(tmp_path, monkeypatch):
    from helpers import make_settings

    settings = make_settings(
        tmp_path, payment_provider="prodamus", prodamus_demo_mode=True
    )
    assert _served_with(monkeypatch, settings)["livemode"] is False
    settings = make_settings(tmp_path, payment_provider="prodamus")
    assert _served_with(monkeypatch, settings)["livemode"] is True


def test_demo_mode_of_an_unused_provider_does_not_hide_real_money(
    tmp_path, monkeypatch
):
    """Флаг Продамуса при приёме через ЮKassa ничего не меняет: деньги настоящие."""
    from helpers import make_settings

    settings = make_settings(tmp_path, prodamus_demo_mode=True)
    assert _served_with(monkeypatch, settings)["livemode"] is True


@pytest.mark.parametrize(
    "name,value",
    [
        ("RECEIPT_ANCHOR_URLS", "https://10.0.0.5"),
        ("RECEIPT_ANCHOR_URLS", "http://a.test"),
        ("RECEIPT_ANCHOR_URLS", "https://a.test:99999"),
        ("RECEIPT_ANCHOR_INTERVAL_SECONDS", "0.001"),
        ("RECEIPT_ANCHOR_INTERVAL_SECONDS", "1e308"),
    ],
)
def test_saas_does_not_start_with_bad_anchor_settings(
    tmp_path, monkeypatch, capsys, name, value
):
    import uvicorn

    from rubl402 import cli

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app))
    monkeypatch.setenv("SAAS_SECRET_KEY", "Zk3+" + "q7Xw9Lp2Rt5Yv8Bn" * 2)
    monkeypatch.setenv(name, value)
    assert main(["saas", "--data-dir", str(tmp_path / "d")]) == cli.EXIT_FAIL
    assert name in capsys.readouterr().err
    assert started == [] and not (tmp_path / "d").exists()


async def test_saas_passes_the_anchor_interval_to_seller_gateways(
    tmp_path, monkeypatch
):
    import uvicorn

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app))
    monkeypatch.setenv("SAAS_SECRET_KEY", "Zk3+" + "q7Xw9Lp2Rt5Yv8Bn" * 2)
    monkeypatch.setenv("RECEIPT_ANCHOR_URLS", "https://a.example")
    monkeypatch.setenv("RECEIPT_ANCHOR_INTERVAL_SECONDS", "3600")
    assert main(["saas", "--data-dir", str(tmp_path / "d")]) == 0
    (app,) = started
    async with app.lifespan():
        # без проброса продавцы заверялись бы раз в сутки при любой настройке
        assert app.registry._anchor_interval == 3600.0
        assert app.registry._anchor_urls == "https://a.example"


@pytest.mark.parametrize("weak", ["k" * 40, " " * 40, "abcdefg" * 6])
def test_saas_refuses_a_guessable_secret(tmp_path, monkeypatch, capsys, weak):
    """Секрет сервиса — он же секрет квитанций всех продавцов."""
    import uvicorn

    from rubl402 import cli

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app))
    monkeypatch.setenv("SAAS_SECRET_KEY", weak)
    assert main(["saas", "--data-dir", str(tmp_path / "d")]) == cli.EXIT_FAIL
    assert "SAAS_SECRET_KEY" in capsys.readouterr().err
    assert started == [] and not (tmp_path / "d").exists()


def test_saas_passes_anchor_addresses_to_the_service(tmp_path, monkeypatch):
    import uvicorn

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app))
    monkeypatch.setenv("SAAS_SECRET_KEY", "Zk3+" + "q7Xw9Lp2Rt5Yv8Bn" * 2)
    monkeypatch.setenv("RECEIPT_ANCHOR_URLS", "https://a.test")
    assert main(["saas", "--data-dir", str(tmp_path / "d")]) == 0
    assert started[0]._anchor_urls == "https://a.test"
