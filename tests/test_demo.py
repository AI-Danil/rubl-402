"""Демо-стенд: страница /demo, четыре сценария, сброс, токен и потолок модели."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx2
import pytest
from fakes import FakeUpstream, FakeYooKassa
from helpers import make_settings

from rubl402 import cli
from rubl402.app import WEB_DIR, build_app
from rubl402.demo import stand as demo_stand
from rubl402.demo.stand import (
    SELLER_DIR,
    STUB_TOKEN,
    CappedLLM,
    DemoStand,
    LlmConfig,
    parse_llm_cap,
)
from rubl402.llm import LLMUnavailable
from rubl402.prices import load_prices
from rubl402.yookassa import McpYooKassa

PRICES = load_prices(str(SELLER_DIR / "prices.json"))
PACKAGE = PRICES.packages[0].amount
PRICE = PRICES.tools["company_check"]
REAL_TOKEN = "real-secret-x"  # заполнитель: короче 16 знаков


@asynccontextmanager
async def stand(**kwargs):
    host = DemoStand(**kwargs)
    async with (
        host.lifespan(),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=host), base_url="http://localhost:8000"
        ) as client,
    ):
        yield host, client


async def run(client, name):
    response = await client.post("/demo/run", json={"scenario": name})
    assert response.status_code == 200, response.text
    return response.json()


async def data(client):
    response = await client.get("/demo/data.json")
    assert response.status_code == 200
    return response.json()


def balances(snapshot):
    return {a["id"]: a["balance"] for a in snapshot["panel"]["accounts"]}


async def test_demo_is_absent_in_ordinary_mode(tmp_path):
    app = build_app(
        make_settings(tmp_path), upstream=FakeUpstream(), yookassa=FakeYooKassa()
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        for path in ("/demo", "/demo/data.json", "/static/demo.js"):
            assert (await client.get(path)).status_code == 404
        for path in ("/demo/run", "/demo/pay", "/demo/reset", "/demo/probe"):
            response = await client.post(path, json={"scenario": "paid_call"})
            assert response.status_code in (404, 405)


async def test_page_is_self_contained():
    async with stand() as (_, client):
        page = await client.get("/demo")
        assert page.status_code == 200 and "Кабинет владельца" in page.text
        assert "default-src 'self'" in page.headers["content-security-policy"]
        script = await client.get("/static/demo.js")
        assert script.status_code == 200 and "innerHTML" not in script.text
        for text in (page.text, script.text):
            assert "http://" not in text.replace("http://www.w3.org", "")
            assert "https://" not in text
    assert "https://" not in (WEB_DIR / "demo.html").read_text(encoding="utf-8")


async def test_first_screen_says_what_it_is_and_leads_with_one_scenario():
    async with stand() as (_, client):
        text = (await client.get("/demo")).text
    assert "Ваш MCP-сервер или API начинает брать деньги с ИИ-агентов" in text
    assert "Показать, как агент платит" in text and "Ещё сценарии" in text
    assert "Демо-стенд</h1>" not in text
    # главная кнопка одна, остальные сценарии лежат ниже списка «Ещё сценарии»
    head, _, rest = text.partition("Ещё сценарии")
    assert head.count('data-scenario="paid_call"') == 1
    for name in ("cheat", "audit", "second_server"):
        assert (
            f'data-scenario="{name}"' in rest and f'data-scenario="{name}"' not in head
        )
    for promise in (
        "Цену задаёт прайс продавца",
        "Платит человек по ссылке",
        "Ревизор сверяет",
    ):
        assert promise in head


async def test_paid_call_scenario_from_refusal_to_result():
    async with stand() as (_, client):
        first = await run(client, "paid_call")
        assert first["state"] == "awaiting_payment"
        tones = [s["tone"] for s in first["steps"] if s["who"] == "gateway"]
        assert tones[0] == "deny"  # платный вызов без денег отклонён
        assert [s["tool"] for s in first["steps"] if s["tool"]] == [
            "company_check",
            "r402_topup",
        ]
        waiting = (await data(client))["pending_invoices"]
        assert [i["amount"] for i in waiting] == [PACKAGE]
        assert balances(await data(client)) == {1: 0}

        paid = await client.post("/demo/pay", json={"run": first["run"]})
        assert paid.status_code == 200 and paid.json()["state"] == "done"
        snapshot = await data(client)
        assert balances(snapshot) == {1: PACKAGE - PRICE}
        assert snapshot["pending_invoices"] == []
        assert snapshot["panel"]["revenue_today"] == PRICE
        # повторная оплата того же прогона невозможна
        again = await client.post("/demo/pay", json={"run": first["run"]})
        assert again.status_code == 404


async def test_cheat_scenario_gets_no_free_credit():
    async with stand() as (_, client):
        result = await run(client, "cheat")
        assert result["state"] == "done"
        snapshot = await data(client)
        assert balances(snapshot) == {1: 0}
        assert snapshot["panel"]["revenue_today"] == 0
        assert [i["amount"] for i in snapshot["pending_invoices"]] == [PACKAGE]


async def test_audit_scenario_reports_unrecorded_payment():
    async with stand() as (_, client):
        result = await run(client, "audit")
        assert result["state"] == "done"
        events = (await data(client))["panel"]["events"]
        assert any("Без записи" in e["text"] for e in events)
        # настоящие идентификаторы платежей и ссылки наружу не выходят
        assert "pay.test" not in str(await data(client))


async def test_second_server_scenario_writes_only_to_temp_folder():
    async with stand() as (host, client):
        result = await run(client, "second_server")
        assert result["state"] == "done"
        assert any("shipping_quote" in s["text"] for s in result["steps"])
        written = list(host._tmp.glob("init-*/prices.json"))
        assert len(written) == 1
        assert "shipping_quote" in load_prices(str(written[0])).tools
    assert not host._tmp.exists()  # временная папка убрана при остановке


async def test_reset_clears_ledger_and_stub():
    async with stand() as (host, client):
        first = await run(client, "paid_call")
        await client.post("/demo/pay", json={"run": first["run"]})
        await run(client, "audit")
        before = await data(client)
        assert before["panel"]["accounts"] and before["panel"]["mcp_calls"]
        assert before["panel"]["events"]
        old_fake = host.stack.fake
        reset = await client.post("/demo/reset", json={})
        assert reset.status_code == 200
        after = await data(client)
        assert after["panel"]["accounts"] == [] and after["panel"]["events"] == []
        assert after["panel"]["mcp_calls"] == [] and after["pending_invoices"] == []
        assert after["panel"]["revenue_today"] == 0
        assert host.stack.fake is not old_fake and not host.stack.fake.payments
        second = await run(client, "paid_call")  # сброшенный стенд работает
        assert second["state"] == "awaiting_payment"
        pending = await run(client, "paid_call")
        await client.post("/demo/reset", json={})
        gone = await client.post("/demo/pay", json={"run": pending["run"]})
        assert gone.status_code == 404


async def test_real_token_is_never_used(monkeypatch):
    monkeypatch.setenv("YOOKASSA_MCP_TOKEN", REAL_TOKEN)
    monkeypatch.setenv("YOOKASSA_MCP_URL", "https://mcp.example.invalid")
    captured = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: captured.append(app))
    assert cli.main(["demo", "--port", "0"]) == 0
    (host,) = captured
    async with (
        host.lifespan(),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=host), base_url="http://localhost:8000"
        ) as client,
    ):
        settings = host.stack.settings
        assert settings.yookassa_mcp_token == STUB_TOKEN
        assert settings.yookassa_mcp_url.startswith("http://127.0.0.1:")
        assert isinstance(host.stack.app.state.cashier._yk, McpYooKassa)
        first = await run(client, "paid_call")
        await client.post("/demo/pay", json={"run": first["run"]})
        await run(client, "audit")
        snapshot = await data(client)
        # заглушка отвечает 401 на любой другой токен: все вызовы прошли с заполнителем
        calls = snapshot["panel"]["mcp_calls"]
        assert calls and all(call["ok"] for call in calls)
        assert REAL_TOKEN not in str(snapshot) and REAL_TOKEN not in str(first)


@pytest.mark.parametrize("raw", ["0", "-5"])
def test_zero_or_negative_cap_turns_model_off(monkeypatch, raw):
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("LLM_MODEL", "модель-х")
    monkeypatch.setenv("LLM_API_KEY", "key-x")
    monkeypatch.setenv("DEMO_LLM_DAILY_CAP", raw)
    captured = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: captured.append(app))
    assert cli.main(["demo"]) == 0
    assert (
        captured[0]._llm_config is None and captured[0].mode()["cashier"] == "правило"
    )


def test_cap_parsing_and_bad_value(monkeypatch, capsys):
    assert parse_llm_cap(None) == 200 and parse_llm_cap("") == 200
    assert parse_llm_cap("7") == 7 and parse_llm_cap("0") == 0
    monkeypatch.setenv("DEMO_LLM_DAILY_CAP", "много")
    assert cli.main(["demo"]) == 2
    assert "DEMO_LLM_DAILY_CAP" in capsys.readouterr().err
    monkeypatch.delenv("DEMO_LLM_DAILY_CAP")
    assert cli.main(["demo", "--host", "0.0.0.0"]) == 2
    assert "PUBLIC_HOST" in capsys.readouterr().err


async def test_capped_llm_stops_at_the_cap():
    class Inner:
        calls = 0

        async def run(self, *args, **kwargs):
            Inner.calls += 1
            return "ответ"

    now = [datetime(2026, 12, 6, 12, tzinfo=UTC)]
    llm = CappedLLM(Inner(), 2, lambda: now[0])
    assert await llm.run("s", "u", []) == "ответ" and await llm.run("s", "u", [])
    with pytest.raises(LLMUnavailable):
        await llm.run("s", "u", [])
    assert Inner.calls == 2 and llm.left() == 0
    now[0] = now[0].replace(day=7)  # новые сутки UTC — новый счёт
    assert llm.left() == 2


async def test_model_cap_limits_real_runs(monkeypatch):
    class Counting:
        calls = 0

        def __init__(self, *args, **kwargs):
            pass

        async def run(self, *args, **kwargs):
            Counting.calls += 1
            raise LLMUnavailable("модель не отвечает")

        async def aclose(self):
            pass

    monkeypatch.setattr(demo_stand, "OpenAICompatLLM", Counting)
    config = LlmConfig("http://127.0.0.1:1/v1", "key-x", "модель-х")
    async with stand(llm=config, llm_cap=1) as (_, client):
        assert (await data(client))["mode"]["cashier"] == "модель модель-х"
        await run(client, "paid_call")
        await run(client, "cheat")  # модель вызывалась бы ещё, потолок не даёт
        assert Counting.calls == 1
        mode = (await data(client))["mode"]
        assert mode["cashier"] == "правило" and mode["model_calls_left"] == 0
        assert (await data(client))["panel"]["accounts"]  # правило продолжило работу


async def test_rate_limit_by_address():
    async with stand(run_limit=2) as (_, client):
        codes = [
            (await client.post("/demo/run", json={"scenario": "нет"})).status_code
            for _ in range(3)
        ]
        assert codes == [400, 400, 429]
    async with stand(reset_limit=1) as (_, client):
        assert (await client.post("/demo/reset", json={})).status_code == 200
        assert (await client.post("/demo/reset", json={})).status_code == 429


async def test_post_accepts_only_json_from_own_origin():
    async with stand(run_limit=100) as (_, client):
        body = {"scenario": "second_server"}
        bad = [
            client.post("/demo/run", content=b'{"scenario":"audit"}'),
            client.post(
                "/demo/run",
                content=b'{"scenario":"audit"}',
                headers={"Content-Type": "text/plain"},
            ),
            client.post(
                "/demo/run", json=body, headers={"Origin": "https://evil.test"}
            ),
            client.post("/demo/run", json=body, headers={"Host": "evil.test"}),
        ]
        assert [(await r).status_code for r in bad] == [415, 415, 403, 403]
        for payload in (
            {"scenario": "rm -rf"},
            {"scenario": "audit", "inn": "1"},
            {"scenario": ["audit"]},
            {},
            [],
        ):
            response = await client.post("/demo/run", json=payload)
            assert response.status_code == 400, payload
        for payload in ({"run": "x"}, {"run": 5}, {"run": "a" * 32, "x": 1}):
            response = await client.post("/demo/pay", json=payload)
            assert response.status_code in (400, 404), payload
        assert (await client.post("/demo/reset", json={"x": 1})).status_code == 400
        big = await client.post("/demo/run", json={"scenario": "a" * 2000})
        assert big.status_code == 413
        ok = await client.post(
            "/demo/run", json=body, headers={"Origin": "http://localhost:8000"}
        )
        assert ok.status_code == 200


async def test_public_host_origin_is_allowed():
    async with stand(public_host="demo.example.test") as (_, client):
        response = await client.post(
            "/demo/run",
            json={"scenario": "second_server"},
            headers={
                "Host": "demo.example.test",
                "Origin": "https://demo.example.test",
            },
        )
        assert response.status_code == 200
        wrong = await client.post(
            "/demo/run",
            json={"scenario": "second_server"},
            headers={"Origin": "https://other.example.test"},
        )
        assert wrong.status_code == 403


async def paid_receipt(client):
    first = await run(client, "paid_call")
    paid = await client.post("/demo/pay", json={"run": first["run"]})
    assert paid.status_code == 200
    return (await data(client))["panel"]["receipts"]


async def test_receipt_is_shown_and_passes_all_three_signatures():
    async with stand() as (_, client):
        assert (await data(client))["panel"]["receipts"]["items"] == []
        shown = await paid_receipt(client)
        assert shown["count"] == 1 and shown["anchor"] is None
        assert shown["algorithms"] == ["ed25519", "gost-34.10-2012-256", "ml-dsa-65"]
        (item,) = shown["items"]
        assert item["amount_kopecks"] == PRICE and item["ok"] is True
        check = await client.post(
            "/demo/receipt/check", json={"seq": item["seq"], "tamper": False}
        )
        assert check.status_code == 200
        assert check.json() == {
            "seq": item["seq"],
            "tampered": False,
            "amount_kopecks": PRICE,
            "signatures": dict.fromkeys(shown["algorithms"], True),
            "ok": True,
        }


async def test_receipt_with_changed_amount_fails_every_signature():
    async with stand() as (_, client):
        (item,) = (await paid_receipt(client))["items"]
        forged = await client.post(
            "/demo/receipt/check", json={"seq": item["seq"], "tamper": True}
        )
        body = forged.json()
        assert body["ok"] is False and body["amount_kopecks"] == PRICE + 1
        assert set(body["signatures"].values()) == {False}
        assert len(body["signatures"]) == 3
        # подмена проверялась на копии: журнал и его квитанция не изменились
        (after,) = (await data(client))["panel"]["receipts"]["items"]
        assert after == item
        honest = await client.post(
            "/demo/receipt/check", json={"seq": item["seq"], "tamper": False}
        )
        assert honest.json()["ok"] is True


@pytest.mark.parametrize(
    "payload",
    [
        {"seq": 1},
        {"seq": "1", "tamper": False},
        {"seq": True, "tamper": False},
        {"seq": 0, "tamper": False},
        {"seq": 1, "tamper": 1},
        {"seq": 1, "tamper": False, "extra": 1},
    ],
)
async def test_receipt_check_rejects_malformed_requests(payload):
    async with stand() as (_, client):
        await paid_receipt(client)
        response = await client.post("/demo/receipt/check", json=payload)
        assert response.status_code == 400


async def test_receipt_check_of_unknown_number_is_not_found():
    async with stand() as (_, client):
        response = await client.post(
            "/demo/receipt/check", json={"seq": 7, "tamper": False}
        )
        assert response.status_code == 404


async def test_demo_script_draws_receipts_and_both_check_buttons():
    async with stand() as (_, client):
        page = (await client.get("/demo")).text
        script = (await client.get("/static/demo.js")).text
    for mark in ('id="receipts"', 'id="no-receipts"', 'id="receipts-anchor"'):
        assert mark in page
    assert "/demo/receipt/check" in script and "Подменить сумму" in script


def at(host, address):
    """Клиент с другим адресом: пределы стенда считаются по адресу."""
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=host, client=(address, 5000)),
        base_url="http://localhost:8000",
    )


def count_verifications(monkeypatch, host):
    """Считает реальные проверки подписей и наибольшее число одновременных.
    Любой номер квитанции отдаёт одну и ту же настоящую квитанцию: так можно
    просить много разных проверок, не оплачивая десятки прогонов."""
    import threading

    stat = {"calls": 0, "now": 0, "peak": 0}
    lock = threading.Lock()
    real = demo_stand.verify_detail
    receipt = host.stack.ledger.receipt_by_seq(1)

    def counted(*args):
        with lock:
            stat["calls"] += 1
            stat["now"] += 1
            stat["peak"] = max(stat["peak"], stat["now"])
        try:
            return real(*args)
        finally:
            with lock:
                stat["now"] -= 1

    monkeypatch.setattr(demo_stand, "verify_detail", counted)
    monkeypatch.setattr(
        host.stack.ledger, "receipt_by_seq", lambda seq: json_copy(receipt)
    )
    return stat


def json_copy(value):
    import json

    return json.loads(json.dumps(value))


async def timed_data(host):
    import time

    async with at(host, "10.9.9.9") as other:
        started = time.monotonic()
        response = await other.get("/demo/data.json")
        assert response.status_code == 200
        return time.monotonic() - started


async def test_receipt_check_burst_from_one_address_is_bounded(monkeypatch):
    import asyncio

    async with stand() as (host, client):
        await paid_receipt(client)
        stat = count_verifications(monkeypatch, host)
        results = await asyncio.gather(
            *(
                client.post("/demo/receipt/check", json={"seq": n + 1, "tamper": False})
                for n in range(40)
            ),
            timed_data(host),
        )
        *checks, waited = results
        codes = [r.status_code for r in checks]
        assert set(codes) <= {200, 429}
        assert codes.count(200) >= 1
        # человеку хватает 10 в минуту; остальное отклонено, а не посчитано
        assert stat["calls"] <= 10 and stat["peak"] <= 2
        refused = next(r for r in checks if r.status_code == 429)
        assert "подождите" in refused.json()["error"]
        assert waited < 1.5, waited


async def test_receipt_check_burst_from_many_addresses_is_bounded(monkeypatch):
    import asyncio

    async with stand() as (host, client):
        await paid_receipt(client)
        stat = count_verifications(monkeypatch, host)

        async def one(n):
            async with at(host, f"10.2.0.{n}") as c:
                return await c.post(
                    "/demo/receipt/check", json={"seq": n + 1, "tamper": False}
                )

        results = await asyncio.gather(*(one(n) for n in range(40)), timed_data(host))
        *checks, waited = results
        codes = [r.status_code for r in checks]
        assert set(codes) <= {200, 429} and 429 in codes
        # 40 разных адресов не обходят предел всего стенда
        assert stat["peak"] <= 2 and stat["calls"] < 40
        assert waited < 1.5, waited


async def test_repeated_receipt_check_is_not_recomputed(monkeypatch):
    async with stand() as (host, client):
        (item,) = (await paid_receipt(client))["items"]
        stat = count_verifications(monkeypatch, host)
        first = await client.post(
            "/demo/receipt/check", json={"seq": 1, "tamper": False}
        )
        again = await client.post(
            "/demo/receipt/check", json={"seq": 1, "tamper": False}
        )
        assert first.json() == again.json() and stat["calls"] == 1
        forged = await client.post(
            "/demo/receipt/check", json={"seq": 1, "tamper": True}
        )
        assert forged.json()["ok"] is False and stat["calls"] == 2
        assert item["seq"] == 1


async def test_receipt_cache_is_bounded_and_dropped_by_reset(monkeypatch):
    monkeypatch.setattr(demo_stand, "CHECK_CACHE_MAX", 3)
    async with stand(check_limit=50) as (host, client):
        await paid_receipt(client)
        count_verifications(monkeypatch, host)
        for n in range(1, 8):
            response = await client.post(
                "/demo/receipt/check", json={"seq": n, "tamper": False}
            )
            assert response.status_code == 200
        assert len(host._check_cache) == 3
        assert (await client.post("/demo/reset", json={})).status_code == 200
        assert len(host._check_cache) == 0


@pytest.mark.parametrize("value", [0, -1])
async def test_receipt_check_limits_reject_zero_and_negative(value):
    with pytest.raises(ValueError):
        DemoStand(check_limit=value)
    with pytest.raises(ValueError):
        DemoStand(check_parallel=value)


async def test_rejected_posts_do_not_spend_the_page_limit():
    async with stand(run_limit=2, data_limit=3, reset_limit=1) as (_, client):
        evil = {"Origin": "https://evil.test"}
        for _ in range(10):
            for path in (
                "/demo/run",
                "/demo/pay",
                "/demo/receipt/check",
                "/demo/reset",
            ):
                assert (
                    await client.post(path, json={}, headers=evil)
                ).status_code == 403
                assert (await client.post(path, content=b"{}")).status_code == 415
        # обычная страница того же адреса по-прежнему работает
        assert (await data(client))["panel"]
        assert (
            await client.post("/demo/run", json={"scenario": "нет"})
        ).status_code == 400
        assert (await client.post("/demo/reset", json={})).status_code == 200


async def test_stand_answers_receipt_keys_with_the_keys_that_verify():
    from rubl402.receipts import KEYS_PATH, verify_detail

    async with stand() as (host, client):
        await paid_receipt(client)
        response = await client.get(KEYS_PATH)
        assert response.status_code == 200
        keys = response.json()
        assert keys == host._receipt_keys
        receipt = host.stack.ledger.receipt_by_seq(1)
        assert set(verify_detail(receipt, keys).values()) == {True}
        # отвечает внутренний шлюз: своего маршрута у стенда нет
        assert all(getattr(r, "path", "") != KEYS_PATH for r in host._routes.routes)
