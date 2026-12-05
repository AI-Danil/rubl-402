import json
import os
import stat
from pathlib import Path

import pytest
from helpers import make_prices

from rubl402.prices import Package, default_prices, load_prices, save_prices


def good():
    return {
        "tools": {"search": 500, "ping": 0},
        "packages": [
            {"id": "a", "title": "A", "amount": 100},
            {"id": "b", "title": "B", "amount": 200},
        ],
    }


def write(tmp_path, data):
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_save_load_roundtrip(tmp_path):
    path = str(tmp_path / "p.json")
    prices = make_prices()
    save_prices(path, prices)
    assert load_prices(path) == prices
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert os.listdir(tmp_path) == ["p.json"]


def test_price_semantics(prices):
    assert prices.price("нет такого") is None
    assert prices.price("ping") == 0 and prices.price("search") == 500
    assert prices.package("p300").amount == 30000 and prices.package("x") is None


def test_exclusive_save_keeps_existing_file(tmp_path):
    path = str(tmp_path / "p.json")
    save_prices(path, make_prices())
    before = Path(path).read_text(encoding="utf-8")
    other = default_prices(["x"])
    with pytest.raises(FileExistsError):
        save_prices(path, other, exclusive=True)
    assert Path(path).read_text(encoding="utf-8") == before and os.listdir(
        tmp_path
    ) == ["p.json"]
    new = str(tmp_path / "n.json")
    save_prices(new, other, exclusive=True)
    assert load_prices(new) == other


def test_save_refuses_invalid_prices(tmp_path):
    bad = make_prices()
    bad.tools["search"] = -1
    with pytest.raises(ValueError, match=r'tools\["search"\]'):
        save_prices(str(tmp_path / "p.json"), bad)
    assert os.listdir(tmp_path) == []


def test_default_prices():
    p = default_prices(["a", "b"])
    assert p.tools == {"a": 500, "b": 500}
    assert [(x.id, x.amount, x.title) for x in p.packages] == [
        ("p100", 10000, "100 ₽"),
        ("p300", 30000, "300 ₽"),
        ("p1000", 100000, "1000 ₽"),
    ]


def test_defaults_applied(tmp_path):
    p = load_prices(write(tmp_path, good()))
    assert (p.max_topup, p.daily_topup_limit, p.compensation_threshold) == (
        500000,
        1500000,
        10000,
    )


def mutate(fn):
    data = good()
    fn(data)
    return data


@pytest.mark.parametrize(
    "data,field",
    [
        (mutate(lambda d: d.update(daily_topup_limt=5)), "daily_topup_limt"),
        (mutate(lambda d: d["packages"][1].update(id="a")), r"packages\[1\]\.id"),
        (
            mutate(lambda d: d["packages"][1].update(amount=100)),
            r"packages\[1\]\.amount",
        ),
        (
            mutate(lambda d: d["packages"][1].update(amount=600000)),
            r"packages\[1\]\.amount",
        ),
        (mutate(lambda d: d["packages"][1].update(title="")), r"packages\[1\]\.title"),
        (mutate(lambda d: d["packages"][0].update(price=1)), r"packages\[0\]\.price"),
        (mutate(lambda d: d.update(max_topup=2000000)), "max_topup"),
        (mutate(lambda d: d["tools"].update(search=True)), r'tools\["search"\]'),
        (mutate(lambda d: d["tools"].update(search=5.0)), r'tools\["search"\]'),
        (mutate(lambda d: d["tools"].update(search=-1)), r'tools\["search"\]'),
        (mutate(lambda d: d["tools"].update(search="5")), r'tools\["search"\]'),
        (mutate(lambda d: d.pop("packages")), "packages"),
        (mutate(lambda d: d.update(max_topup=0)), "max_topup"),
        (
            mutate(lambda d: d.update(compensation_threshold=True)),
            "compensation_threshold",
        ),
    ],
)
def test_bad_file_names_field(tmp_path, data, field):
    with pytest.raises(ValueError, match=field):
        load_prices(write(tmp_path, data))


def test_not_json(tmp_path):
    path = tmp_path / "p.json"
    path.write_text("{oops", encoding="utf-8")
    with pytest.raises(ValueError):
        load_prices(str(path))


def test_package_dataclass_equality():
    assert Package("a", "A", 1) == Package("a", "A", 1)
