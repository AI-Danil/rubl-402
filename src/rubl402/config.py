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
    db_path: str = "rubl402.db"
    prices_path: str = "prices.json"
    seller_name: str = ""
    panel_password: str = field(default="", repr=False)
    telegram_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    invoices_enabled: bool = False
    # payment — create_payment; invoice — create_invoice (магазин требует чек)
    topup_mode: str = "payment"
    public_host: str = ""
    audit_interval_seconds: float = 300.0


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
        elif f.name == "audit_interval_seconds":
            values[f.name] = _parse_interval(name, raw)
        elif f.name == "topup_mode":
            if raw not in ("payment", "invoice"):
                raise ValueError(f"{name}: ожидается payment или invoice")
            values[f.name] = raw
        elif f.name == "invoices_enabled":
            values[f.name] = _parse_bool(name, raw)
        elif f.name == "public_host":
            values[f.name] = _parse_host(name, raw)
        else:
            values[f.name] = raw
    return Settings(**values)  # type: ignore[arg-type]
