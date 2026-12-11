import dataclasses

import pytest

from rubl402.config import Settings, load_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for f in dataclasses.fields(Settings):
        monkeypatch.delenv(f.name.upper(), raising=False)


def test_defaults():
    s = load_settings()
    assert s.yookassa_mcp_url == "https://mcp.yookassa.ru"
    assert s.db_path == "rubl402.db"
    assert s.prices_path == "prices.json"
    assert s.audit_interval_seconds == 300
    assert s.invoices_enabled is False
    assert s.llm_extra_headers == {}
    assert s.yookassa_mcp_token == ""


def test_extra_body_from_env(monkeypatch):
    monkeypatch.setenv("LLM_EXTRA_BODY", '{"reasoning_effort":"none"}')
    assert load_settings().llm_extra_body == {"reasoning_effort": "none"}
    monkeypatch.setenv("LLM_EXTRA_BODY", '["invalid"]')
    with pytest.raises(ValueError, match="LLM_EXTRA_BODY"):
        load_settings()


def test_empty_string_is_absent(monkeypatch):
    monkeypatch.setenv("DB_PATH", "")
    monkeypatch.setenv("AUDIT_INTERVAL_SECONDS", "")
    s = load_settings()
    assert s.db_path == "rubl402.db" and s.audit_interval_seconds == 300


def test_secrets_not_in_repr(monkeypatch):
    values = {
        "YOOKASSA_MCP_TOKEN": "tok-ya",
        "UPSTREAM_TOKEN": "tok-up",
        "LLM_API_KEY": "key-llm",
        "PANEL_PASSWORD": "pw-panel",
        "TELEGRAM_TOKEN": "tok-tg",
    }
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("LLM_EXTRA_HEADERS", '{"X-Key": "hdr-secret"}')
    s = load_settings()
    text = repr(s)
    for v in [*values.values(), "hdr-secret"]:
        assert v not in text
    assert s.yookassa_mcp_token == "tok-ya" and s.upstream_token == "tok-up"
    assert s.llm_api_key == "key-llm" and s.panel_password == "pw-panel"
    assert s.telegram_token == "tok-tg"
    assert s.llm_extra_headers == {"X-Key": "hdr-secret"}


def test_bad_env_names_variable(monkeypatch):
    monkeypatch.setenv("AUDIT_INTERVAL_SECONDS", "часто")
    with pytest.raises(ValueError, match="AUDIT_INTERVAL_SECONDS"):
        load_settings()


@pytest.mark.parametrize("bad", ["0", "-5", "nan", "inf"])
def test_audit_interval_must_be_positive(monkeypatch, bad):
    monkeypatch.setenv("AUDIT_INTERVAL_SECONDS", bad)
    with pytest.raises(ValueError, match="AUDIT_INTERVAL_SECONDS") as e:
        load_settings()
    assert bad not in str(e.value)


@pytest.mark.parametrize("bad", ["[]", '{"a": 1}', "not json", '"s"'])
def test_extra_headers_must_be_json_object_of_strings(monkeypatch, bad):
    monkeypatch.setenv("LLM_EXTRA_HEADERS", bad)
    with pytest.raises(ValueError, match="LLM_EXTRA_HEADERS") as e:
        load_settings()
    assert bad not in str(e.value)


def test_invoices_flag(monkeypatch):
    monkeypatch.setenv("INVOICES_ENABLED", "true")
    assert load_settings().invoices_enabled is True
    monkeypatch.setenv("INVOICES_ENABLED", "false")
    assert load_settings().invoices_enabled is False
    monkeypatch.setenv("INVOICES_ENABLED", "yes")
    with pytest.raises(ValueError, match="INVOICES_ENABLED"):
        load_settings()


def test_public_host_no_scheme(monkeypatch):
    monkeypatch.setenv("PUBLIC_HOST", "gw.example.ru:8443")
    assert load_settings().public_host == "gw.example.ru:8443"
    monkeypatch.setenv("PUBLIC_HOST", "https://gw.example.ru")
    with pytest.raises(ValueError, match="PUBLIC_HOST"):
        load_settings()


def test_topup_mode(monkeypatch):
    monkeypatch.delenv("RUBL402_TOPUP_MODE", raising=False)
    assert load_settings().topup_mode == "payment"  # безопасный и прежний режим
    monkeypatch.setenv("RUBL402_TOPUP_MODE", "invoice")
    assert load_settings().topup_mode == "invoice"
    monkeypatch.setenv("RUBL402_TOPUP_MODE", "")
    assert load_settings().topup_mode == "payment"


@pytest.mark.parametrize("bad", ["Invoice", "invoices", "true", "0"])
def test_topup_mode_rejects_unknown_value(monkeypatch, bad):
    monkeypatch.setenv("RUBL402_TOPUP_MODE", bad)
    with pytest.raises(ValueError, match="RUBL402_TOPUP_MODE"):
        load_settings()


def test_address_limits_default_and_env(monkeypatch):
    s = load_settings()
    assert s.calls_per_minute_per_address == 120
    assert s.max_concurrent_free_per_address == 4
    monkeypatch.setenv("CALLS_PER_MINUTE_PER_ADDRESS", "600")
    monkeypatch.setenv("MAX_CONCURRENT_FREE_PER_ADDRESS", "16")
    s = load_settings()
    assert s.calls_per_minute_per_address == 600
    assert s.max_concurrent_free_per_address == 16


@pytest.mark.parametrize("bad", ["0", "-5", "1.5", "много", "9999999999"])
def test_address_limits_reject_unsafe_values(monkeypatch, bad):
    # ноль и отрицательное не означают «без предела»
    monkeypatch.setenv("CALLS_PER_MINUTE_PER_ADDRESS", bad)
    with pytest.raises(ValueError, match="CALLS_PER_MINUTE_PER_ADDRESS"):
        load_settings()


# --- заверение журнала и секрет квитанций ---


@pytest.mark.parametrize(
    "bad",
    ["0", "-5", "nan", "inf", "0.001", "1e-9", "59.9", "1e308", "2592001", "день"],
)
def test_anchor_interval_is_between_a_minute_and_thirty_days(monkeypatch, bad):
    monkeypatch.setenv("RECEIPT_ANCHOR_INTERVAL_SECONDS", bad)
    with pytest.raises(ValueError, match="RECEIPT_ANCHOR_INTERVAL_SECONDS") as e:
        load_settings()
    assert "от 60" in str(e.value)


@pytest.mark.parametrize("good", ["60", "3600.5", "86400", "2592000"])
def test_anchor_interval_inside_the_range_is_taken(monkeypatch, good):
    monkeypatch.setenv("RECEIPT_ANCHOR_INTERVAL_SECONDS", good)
    assert load_settings().receipt_anchor_interval_seconds == float(good)


def test_audit_interval_keeps_its_own_range(monkeypatch):
    """Сверка платежей идёт чаще раза в минуту: границы заверения её не касаются."""
    monkeypatch.setenv("AUDIT_INTERVAL_SECONDS", "5")
    assert load_settings().audit_interval_seconds == 5.0


@pytest.mark.parametrize(
    "weak",
    [
        " " * 32,
        "a" * 32,
        "abcdefg" * 6,  # семь разных знаков
        "  " + "abcdefgh12345" * 2 + "   ",  # без пробелов по краям короче 32
        "короткий",
    ],
)
def test_weak_receipt_secret_stops_the_start(monkeypatch, weak):
    monkeypatch.setenv("RECEIPT_SECRET_KEY", weak)
    with pytest.raises(ValueError, match="RECEIPT_SECRET_KEY") as e:
        load_settings()
    assert weak.strip() == "" or weak.strip() not in str(e.value)


def test_random_receipt_secret_is_taken_as_is(monkeypatch):
    secret = "Zk3+" + "q7Xw9Lp2Rt5Yv8Bn" * 2
    monkeypatch.setenv("RECEIPT_SECRET_KEY", secret)
    assert load_settings().receipt_secret_key == secret


@pytest.mark.parametrize(
    "bad",
    [
        "https://10.0.0.5",
        "https://169.254.169.254",
        "https://localhost",
        "https://LOCALHOST.",
        "https://x.localhost",
        "https://[::1]",
        "https://[::ffff:10.0.0.1]",
        "https://127.0.0.1:8443",
        "https://127.1",
        "https://0x7f.0.0.1",
        "https://2130706433",
        "https://0.0.0.0",
        "https://192.168.1.1/",
        "https://a.test:99999",
        "https://a.test:0",
        "https://a.test,https://10.0.0.5",
        "http://a.test",
    ],
)
def test_calendar_addresses_are_checked_when_settings_are_read(monkeypatch, bad):
    monkeypatch.setenv("RECEIPT_ANCHOR_URLS", bad)
    with pytest.raises(ValueError, match="RECEIPT_ANCHOR_URLS"):
        load_settings()


def test_public_calendar_addresses_pass(monkeypatch):
    raw = "https://alice.btc.calendar.opentimestamps.org, https://93.184.216.34:8443"
    monkeypatch.setenv("RECEIPT_ANCHOR_URLS", raw)
    assert load_settings().receipt_anchor_urls == raw


@pytest.mark.parametrize("bad", ["86401", "1e308"])
def test_audit_interval_has_a_ceiling(monkeypatch, bad):
    """Сверка платежей реже раза в сутки — это выключенная сверка: оплаченный,
    но не зачисленный платёж так и останется незамеченным."""
    monkeypatch.setenv("AUDIT_INTERVAL_SECONDS", bad)
    with pytest.raises(ValueError, match="AUDIT_INTERVAL_SECONDS"):
        load_settings()


def test_audit_interval_of_a_day_is_taken(monkeypatch):
    monkeypatch.setenv("AUDIT_INTERVAL_SECONDS", "86400")
    assert load_settings().audit_interval_seconds == 86400.0


def test_receipt_is_off_until_vat_code_is_set(monkeypatch):
    monkeypatch.delenv("YOOKASSA_RECEIPT_VAT_CODE", raising=False)
    assert load_settings().yookassa_receipt_vat_code == 0
    monkeypatch.setenv("YOOKASSA_RECEIPT_VAT_CODE", "4")
    monkeypatch.setenv("YOOKASSA_RECEIPT_TAX_SYSTEM_CODE", "2")
    monkeypatch.setenv("YOOKASSA_RECEIPT_SUBJECT", "service")
    s = load_settings()
    assert (
        s.yookassa_receipt_vat_code,
        s.yookassa_receipt_tax_system_code,
        s.yookassa_receipt_subject,
    ) == (4, 2, "service")


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("YOOKASSA_RECEIPT_VAT_CODE", "0"),
        ("YOOKASSA_RECEIPT_VAT_CODE", "13"),
        ("YOOKASSA_RECEIPT_VAT_CODE", "20%"),
        ("YOOKASSA_RECEIPT_TAX_SYSTEM_CODE", "7"),
        ("YOOKASSA_RECEIPT_SUBJECT", "advance"),
    ],
)
def test_receipt_settings_reject_unknown_values(monkeypatch, name, bad):
    monkeypatch.setenv(name, bad)
    with pytest.raises(ValueError):
        load_settings()
