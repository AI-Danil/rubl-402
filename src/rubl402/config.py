"""Настройки из переменных окружения. Секреты не попадают в repr."""

import json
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
    # payment — create_payment; invoice — create_invoice (счёт с корзиной)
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
    # Чек 54-ФЗ в платеже и счёте ЮKassa. 0 — чек не передаётся: ставку НДС
    # шлюз не угадывает, её задаёт продавец (1 — без НДС … 12 — 22/122).
    yookassa_receipt_vat_code: int = 0
    yookassa_receipt_tax_system_code: int = 0  # 0 — не передавать; иначе 1–6
    yookassa_receipt_subject: str = "payment"  # предмет расчёта: payment или service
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


# Сверка реже раза в сутки (или 1e308) — это выключенная сверка при включённой
# настройке: оплаченный, но не зачисленный платёж никто не заметит.
AUDIT_INTERVAL_MAX_S = 86400.0


def _parse_interval(name: str, raw: str) -> float:
    message = f"{name}: ожидается число секунд больше нуля и не больше суток"
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(message) from None
    # not (0 < x <= max): NaN не проходит ни одно сравнение
    if not 0 < value <= AUDIT_INTERVAL_MAX_S:
        raise ValueError(message)
    return value


# Заверение чаще раза в минуту — это поток запросов к чужому календарю, а
# интервал больше месяца (или 1e308, на котором падает timedelta) означает, что
# заверения нет вовсе, хотя в настройках оно включено.
ANCHOR_INTERVAL_MIN_S = 60.0
ANCHOR_INTERVAL_MAX_S = 30 * 86400.0


def parse_anchor_interval(name: str, raw: str) -> float:
    message = (
        f"{name}: ожидается число секунд от {ANCHOR_INTERVAL_MIN_S:.0f} "
        f"до {ANCHOR_INTERVAL_MAX_S:.0f} (30 суток)"
    )
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(message) from None
    # not (a <= x <= b), а не x < a or x > b: NaN не проходит ни одно сравнение
    if not ANCHOR_INTERVAL_MIN_S <= value <= ANCHOR_INTERVAL_MAX_S:
        raise ValueError(message)
    return value


RECEIPT_SECRET_MIN = 32
RECEIPT_SECRET_MIN_DISTINCT = 8


def check_receipt_secret(name: str, raw: str | None) -> str:
    """Секрет квитанций как есть либо ValueError.

    Длина считается без пробелов по краям, и разных знаков должно быть не меньше
    восьми: строку из 32 пробелов или одной буквы подбирают сразу, а с ней —
    все три ключа подписи. Сам секрет не обрезается: от его байт зависят ключи.
    """
    core = (raw or "").strip()
    if len(core) < RECEIPT_SECRET_MIN or len(set(core)) < RECEIPT_SECRET_MIN_DISTINCT:
        raise ValueError(
            f"{name}: нужен случайный секрет не короче {RECEIPT_SECRET_MIN} знаков, "
            f"в нём не меньше {RECEIPT_SECRET_MIN_DISTINCT} разных "
            "(например, `openssl rand -base64 48`)"
        )
    return raw  # type: ignore[return-value]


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


def _parse_code(name: str, raw: str, top: int) -> int:
    # 0 в окружении не принимается: «чек выключен» — это пустая переменная,
    # а ноль в справочнике ЮKassa ничего не значит.
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= top:
        raise ValueError(f"{name}: ожидается целое от 1 до {top}")
    return int(raw)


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
        elif f.name == "audit_interval_seconds":
            values[f.name] = _parse_interval(name, raw)
        elif f.name == "receipt_anchor_interval_seconds":
            values[f.name] = parse_anchor_interval(name, raw)
        elif f.name == "receipt_secret_key":
            values[f.name] = check_receipt_secret(name, raw)
        elif f.name == "receipt_anchor_urls":
            # Разбор здесь, а не при сборке шлюза: в режиме сервиса шлюз продавца
            # собирается при первом обращении, и неверный адрес ронял бы его там.
            # Импорт внутри: anchor тянет сетевые библиотеки, настройкам они не нужны.
            from rubl402.anchor import parse_urls

            parse_urls(name, raw)
            values[f.name] = raw
        elif f.name in (
            "calls_per_minute_per_address",
            "max_concurrent_free_per_address",
        ):
            values[f.name] = _parse_positive_int(name, raw)
        elif f.name == "yookassa_receipt_vat_code":
            values[f.name] = _parse_code(name, raw, 12)
        elif f.name == "yookassa_receipt_tax_system_code":
            values[f.name] = _parse_code(name, raw, 6)
        elif f.name == "yookassa_receipt_subject":
            if raw not in ("payment", "service"):
                raise ValueError(f"{name}: ожидается payment или service")
            values[f.name] = raw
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
