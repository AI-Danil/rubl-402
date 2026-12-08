"""Настройки из переменных окружения. Секреты не попадают в repr."""

import json
import math
import os
import re
from dataclasses import dataclass, field, fields


@dataclass
class Settings:
    yookassa_mcp_url: str = "https://mcp.yookassa.ru"
    yookassa_mcp_token: str = field(default="", repr=False)
    upstream_url: str = ""
    upstream_token: str = field(default="", repr=False)
    llm_base_url: str = ""
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    llm_extra_headers: dict[str, str] = field(default_factory=dict, repr=False)
    llm_extra_body: dict = field(default_factory=dict, repr=False)
    db_path: str = "rubl402.db"
    prices_path: str = "prices.json"
    seller_name: str = ""
    panel_password: str = field(default="", repr=False)
    telegram_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    invoices_enabled: bool = False
    # payment — create_payment; invoice — create_invoice (магазин требует чек)
    topup_mode: str = "payment"
    # пределы на адрес для счетов без зачислений; для демо за общим NAT поднимают
    calls_per_minute_per_address: int = 120
    max_concurrent_free_per_address: int = 4
    public_host: str = ""
    # yookassa (по умолчанию) или prodamus; Продамус работает только с PUBLIC_HOST
    payment_provider: str = "yookassa"
    prodamus_form_url: str = ""
    prodamus_secret_key: str = field(default="", repr=False)
    prodamus_demo_mode: bool = False
    audit_interval_seconds: float = 300.0
    # пусто — квитанции выключены; короткий секрет останавливает запуск
    receipt_secret_key: str = field(default="", repr=False)
    # календари OpenTimestamps через запятую; пусто — наружу ничего не уходит
    receipt_anchor_urls: str = ""
    receipt_anchor_interval_seconds: float = 86400.0


PROVIDERS = ("yookassa", "prodamus")
TOPUP_ENV = "RUBL402_TOPUP_MODE"  # единственная переменная с префиксом
_HOST_RE = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")


def _parse_headers(name: str, raw: str) -> dict[str, str]:
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError(f"{name}: ожидается JSON-объект строк") from None
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in data.items()
    ):
        raise ValueError(f"{name}: ожидается JSON-объект строк")
    return data


def _parse_interval(name: str, raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name}: ожидается число больше нуля") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name}: ожидается число больше нуля")
    return value


def _parse_positive_int(name: str, raw: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", raw) or int(raw) < 1:
        raise ValueError(f"{name}: ожидается целое число больше нуля")
    return int(raw)


def _parse_bool(name: str, raw: str) -> bool:
    if raw in ("true", "false"):
        return raw == "true"
    raise ValueError(f"{name}: ожидается true или false")


def _parse_host(name: str, raw: str) -> str:
    if not _HOST_RE.fullmatch(raw):
        raise ValueError(f"{name}: ожидается «хост» или «хост:порт» без схемы")
    return raw


def load_settings() -> Settings:
    values: dict[str, object] = {}
    for f in fields(Settings):
        name = TOPUP_ENV if f.name == "topup_mode" else f.name.upper()
        raw = os.environ.get(name, "")
        if raw == "":
            continue
        if f.name == "llm_extra_headers":
            values[f.name] = _parse_headers(name, raw)
        elif f.name == "llm_extra_body":
            try:
                body = json.loads(raw)
            except ValueError:
                raise ValueError(f"{name}: ожидается JSON-объект") from None
            if not isinstance(body, dict) or body.keys() & {
                "messages",
                "tools",
                "model",
                "tool_choice",
                "stream",
            }:
                raise ValueError(
                    f"{name}: ожидается JSON-объект с дополнительными полями"
                )
            values[f.name] = body
        elif f.name in ("audit_interval_seconds", "receipt_anchor_interval_seconds"):
            values[f.name] = _parse_interval(name, raw)
        elif f.name in (
            "calls_per_minute_per_address",
            "max_concurrent_free_per_address",
        ):
            values[f.name] = _parse_positive_int(name, raw)
        elif f.name == "topup_mode":
            if raw not in ("payment", "invoice"):
                raise ValueError(f"{name}: ожидается payment или invoice")
            values[f.name] = raw
        elif f.name in ("invoices_enabled", "prodamus_demo_mode"):
            values[f.name] = _parse_bool(name, raw)
        elif f.name == "payment_provider":
            if raw not in PROVIDERS:
                raise ValueError(f"{name}: ожидается yookassa или prodamus")
            values[f.name] = raw
        elif f.name == "public_host":
            values[f.name] = _parse_host(name, raw)
        else:
            values[f.name] = raw
    return Settings(**values)  # type: ignore[arg-type]
