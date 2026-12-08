import base64
import json
import shutil
import subprocess
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx2
import pytest
from fakes import FakeUpstream, FakeYooKassa
from helpers import make_settings, register_payment

from rubl402.app import WEB_DIR, build_app
from rubl402.money import rub_text


def authorization(value):
    raw = base64.b64encode(f"любой:{value}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


@asynccontextmanager
async def panel(tmp_path, password="пароль", **kwargs):
    app = build_app(
        make_settings(tmp_path, panel_password=password),
        upstream=FakeUpstream(),
        yookassa=FakeYooKassa(),
        **kwargs,
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        yield app, client


async def test_access_and_data_headers(tmp_path):
    async with panel(tmp_path) as (_, client):
        for path in ("/panel", "/panel/data.json"):
            denied = await client.get(path)
            assert denied.status_code == 401
            assert (
                denied.headers["www-authenticate"]
                == 'Basic realm="rubl402", charset="UTF-8"'
            )
            ok = await client.get(path, headers=authorization("пароль"))
            assert ok.status_code == 200
            assert "frame-ancestors 'none'" in ok.headers["content-security-policy"]
            assert ok.headers["x-content-type-options"] == "nosniff"
        assert set(ok.json()) == {
            "revenue_today",
            "accounts",
            "mcp_calls",
            "events",
            "receipts",
        }
        assert ok.json()["receipts"] is None  # без ключа квитанций показывать нечего
        assert ok.headers["cache-control"] == "no-store"
        js = await client.get("/static/panel.js")
        assert (
            js.status_code == 200
            and "innerHTML" not in js.text
            and "textContent" in js.text
        )
        assert js.headers["x-content-type-options"] == "nosniff"
        assert "default-src 'self'" in js.headers["content-security-policy"]
        assert (await client.get("/static/%2e%2e/config.py")).status_code == 404


async def test_panel_disabled_and_no_static_template_bypass(tmp_path):
    async with panel(tmp_path, password="") as (_, client):
        for path in ("/panel", "/panel/data.json", "/static/panel.html"):
            assert (await client.get(path)).status_code == 404


async def test_guess_limit_without_charging_valid_or_absent_headers(tmp_path):
    async with panel(tmp_path) as (app, client):
        for _ in range(11):
            assert (await client.get("/panel")).status_code == 401
            assert (
                await client.get("/panel", headers=authorization("пароль"))
            ).status_code == 200
        for _ in range(10):
            assert (
                await client.get("/panel", headers=authorization("ошибка"))
            ).status_code == 401
        assert (
            await client.get("/panel/data.json", headers={"Authorization": "Basic %"})
        ).status_code == 429
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app, client=("192.0.2.2", 0)),
            base_url="http://test",
        ) as other:
            assert (
                await other.get("/panel", headers=authorization("пароль"))
            ).status_code == 200


async def test_panel_data_redaction_and_utc_boundary(tmp_path, monkeypatch):
    now = datetime(2026, 12, 6, 10, tzinfo=UTC)
    async with panel(tmp_path, now=lambda: now) as (app, client):
        ledger = app.state.ledger
        acc = ledger.create_account("private-hash")
        private_id = "12345678-1234-1234-1234-123456789abc"
        register_payment(ledger, acc, private_id, 10000, "https://pay.test/p")
        ledger.credit_payment(private_id, 10000)
        for at in ("2026-12-05T23:59:59+00:00", "2026-12-06T00:00:00.000000+00:00"):
            monkeypatch.setattr(
                "rubl402.ledger._now", lambda at=at: datetime.fromisoformat(at)
            )
            c = ledger.charge(acc, 250, "справка")
            ledger.close_charge(c)
        for i in range(54):
            ledger.add_event("test", str(i))
            ledger.log_mcp_call(
                "auditor",
                "get_invoice",
                {"id": "in-" + private_id, "key": "tok-1"},
                True,
                private_id,
            )
        ledger.add_event("test", "")
        ledger.add_event(
            "test",
            f"<script>alert(1)</script> https://pay.test/p {private_id} " + "я" * 700,
        )
        res = await client.get("/panel/data.json", headers=authorization("пароль"))
        assert res.status_code == 200
        data = res.json()
        assert data["revenue_today"] == 250 and data["accounts"][0]["balance"] == 9500
        assert len(data["events"]) == len(data["mcp_calls"]) == 50
        assert (
            data["mcp_calls"][0]["tool"] == "get_invoice"
            and data["mcp_calls"][0]["ok"] is True
        )
        assert "<script>alert(1)</script>" in data["events"][0]["text"]
        assert len(data["events"][0]["text"]) <= 500 and data["events"][1]["text"] == ""
        assert all(
            v not in res.text for v in (private_id, "pay.test", "tok-1", "private-hash")
        )


def test_panel_rubles_match_python():
    node = shutil.which("node")
    if not node:
        pytest.skip("Требуется Node для проверки JS")
    amounts = [-12345, -50, 0, 10000, 10050, 999999]
    js = (WEB_DIR / "panel.js").read_text()
    command = (
        js + "\nconsole.log(JSON.stringify(" + json.dumps(amounts) + ".map(rubText)))"
    )
    result = subprocess.run(
        [node, "-"], input=command, text=True, capture_output=True, check=True
    )
    assert json.loads(result.stdout) == [rub_text(n) for n in amounts]


def test_panel_polling_stops_for_login_and_retries_network_failure():
    node = shutil.which("node")
    if not node:
        pytest.skip("Требуется Node для проверки JS")
    js = (WEB_DIR / "panel.js").read_text()
    check = """
const state = {dataset:{}};
global.document = {getElementById: () => state};
const timers = [];
global.window = {setTimeout: (fn, ms) => timers.push(ms)};
(async () => {
    global.fetch = async () => ({status:401});
    await refresh();
    const before = [state.textContent, timers.length];
    global.fetch = async () => {throw new Error("offline")};
    await refresh();
    console.log(JSON.stringify([before, state.textContent, timers]));
})();
"""
    result = subprocess.run(
        [node, "-"], input=js + "\n" + check, text=True, capture_output=True, check=True
    )
    assert json.loads(result.stdout) == [["нужен вход", 0], "нет связи", [2000]]
