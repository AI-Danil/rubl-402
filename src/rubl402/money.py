"""Деньги: целые копейки внутри, строка «100.00» для ЮKassa, «5 ₽» для людей."""

import re
from decimal import Decimal

_VALUE_RE = re.compile(r"[0-9]{1,12}(\.[0-9]{1,2})?")


def _check_int(kopecks: object) -> int:
    if type(kopecks) is not int:
        raise ValueError("сумма должна быть целым числом копеек")
    return kopecks


def to_kopecks(value: str) -> int:
    if not isinstance(value, str) or not _VALUE_RE.fullmatch(value):
        raise ValueError("сумма должна иметь вид 100 или 100.50")
    return int(Decimal(value) * 100)


def to_value(kopecks: int) -> str:
    kopecks = _check_int(kopecks)
    if kopecks < 0:
        raise ValueError("сумма для ЮKassa не может быть отрицательной")
    return f"{kopecks // 100}.{kopecks % 100:02d}"


def rub_text(kopecks: int) -> str:
    kopecks = _check_int(kopecks)
    sign = "-" if kopecks < 0 else ""
    rubles, rest = divmod(abs(kopecks), 100)
    if rest:
        return f"{sign}{rubles},{rest:02d} ₽"
    return f"{sign}{rubles} ₽"
