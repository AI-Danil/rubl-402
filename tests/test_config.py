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
