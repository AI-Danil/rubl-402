"""Прайс: цены инструментов, пакеты пополнения, пределы. Хранится в JSON."""

# ruff: noqa: TRY004 — контракт задачи: любое нарушение файла прайса даёт ValueError с именем поля

import json
import os
import tempfile
from dataclasses import dataclass, field

from rubl402.money import rub_text


@dataclass
class Package:
    id: str
    title: str
    amount: int


@dataclass
class PriceList:
    tools: dict[str, int] = field(default_factory=dict)
    packages: list[Package] = field(default_factory=list)
    max_topup: int = 500000
    daily_topup_limit: int = 1500000
    compensation_threshold: int = 10000

    def price(self, tool: str) -> int | None:
        """None — инструмент не продаётся; 0 — бесплатно."""
        return self.tools.get(tool)

    def package(self, package_id: str) -> Package | None:
        for package in self.packages:
            if package.id == package_id:
                return package
        return None


_TOP_KEYS = {
    "tools",
    "packages",
    "max_topup",
    "daily_topup_limit",
    "compensation_threshold",
}
_PACKAGE_KEYS = {"id", "title", "amount"}


def _is_int(value: object) -> bool:
    return type(value) is int


def _limit(data: dict, name: str, default: int) -> int:
    value = data.get(name, default)
    if not _is_int(value) or value <= 0:
        raise ValueError(f"{name}: нужно целое число копеек больше нуля")
    return value


def _parse(data: object) -> PriceList:
    if not isinstance(data, dict):
        raise ValueError("прайс: ожидается JSON-объект")
    for key in data:
        if key not in _TOP_KEYS:
            raise ValueError(f"{key}: неизвестное поле прайса")
    if "packages" not in data:
        raise ValueError("packages: обязательное поле")
    tools = data.get("tools", {})
    if not isinstance(tools, dict):
        raise ValueError("tools: ожидается объект")
    for name, price in tools.items():
        if not _is_int(price) or price < 0:
            raise ValueError(
                f'tools["{name}"]: цена должна быть целым числом копеек не меньше нуля'
            )
    max_topup = _limit(data, "max_topup", 500000)
    daily = _limit(data, "daily_topup_limit", 1500000)
    threshold = _limit(data, "compensation_threshold", 10000)
    if max_topup > daily:
        raise ValueError("max_topup: больше daily_topup_limit")
    raw = data["packages"]
    if not isinstance(raw, list):
        raise ValueError("packages: ожидается список")
    packages: list[Package] = []
    for i, item in enumerate(raw):
        where = f"packages[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where}: ожидается объект")
        for key in item:
            if key not in _PACKAGE_KEYS:
                raise ValueError(f"{where}.{key}: неизвестное поле пакета")
        pid, title, amount = item.get("id"), item.get("title"), item.get("amount")
        if not isinstance(pid, str) or not pid:
            raise ValueError(f"{where}.id: нужна непустая строка")
        if not isinstance(title, str) or not title:
            raise ValueError(f"{where}.title: нужна непустая строка")
        if not _is_int(amount) or amount <= 0:
            raise ValueError(f"{where}.amount: нужно целое число копеек больше нуля")
        if any(p.id == pid for p in packages):
            raise ValueError(f"{where}.id: повтор идентификатора")
        if any(p.amount == amount for p in packages):
            raise ValueError(f"{where}.amount: такая сумма уже есть у другого пакета")
        if amount > max_topup:
            raise ValueError(f"{where}.amount: больше max_topup")
        packages.append(Package(pid, title, amount))
    return PriceList(
        tools=dict(tools),
        packages=packages,
        max_topup=max_topup,
        daily_topup_limit=daily,
        compensation_threshold=threshold,
    )


def _to_dict(prices: PriceList) -> dict:
    return {
        "tools": dict(prices.tools),
        "packages": [
            {"id": p.id, "title": p.title, "amount": p.amount} for p in prices.packages
        ],
        "max_topup": prices.max_topup,
        "daily_topup_limit": prices.daily_topup_limit,
        "compensation_threshold": prices.compensation_threshold,
    }


def load_prices(path: str) -> PriceList:
    with open(path, encoding="utf-8") as handle:
        try:
            data = json.load(handle)
        except ValueError:
            raise ValueError("прайс: файл не является JSON") from None
    return _parse(data)


def save_prices(path: str, prices: PriceList, *, exclusive: bool = False) -> None:
    text = (
        json.dumps(_to_dict(_parse(_to_dict(prices))), ensure_ascii=False, indent=2)
        + "\n"
    )
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".prices-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o600)
        if exclusive:
            os.link(
                tmp, path
            )  # FileExistsError, если файл уже есть; существующий не трогаем
        else:
            os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def default_prices(tool_names: list[str]) -> PriceList:
    return PriceList(
        tools={name: 500 for name in tool_names},
        packages=[
            Package(f"p{rub}", rub_text(rub * 100), rub * 100)
            for rub in (100, 300, 1000)
        ],
    )
