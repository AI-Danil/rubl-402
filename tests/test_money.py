import pytest

from rubl402.money import rub_text, to_kopecks, to_value


def test_money_roundtrip():
    assert to_kopecks("100.00") == 10000
    assert to_kopecks("0.50") == 50
    assert to_kopecks("7") == 700
    assert to_value(10000) == "100.00"
    assert to_value(5) == "0.05"
    assert to_value(0) == "0.00"


def test_money_rejects_fractions_of_kopeck():
    with pytest.raises(ValueError):
        to_kopecks("1.005")


def test_rub_text():
    assert rub_text(500) == "5 ₽" and rub_text(10050) == "100,50 ₽"
    assert rub_text(0) == "0 ₽" and rub_text(5) == "0,05 ₽" and rub_text(-500) == "-5 ₽"
    assert rub_text(100000) == "1000 ₽"
    assert rub_text(-5) == "-0,05 ₽"


@pytest.mark.parametrize(
    "bad",
    [
        "1234567890123456789012345678.015",
        "1234567890123",
        "1.500",
        "-1",
        "",
        " 1",
        "NaN",
        "1.",
        ".5",
        "1e3",
        "١",
    ],
)
def test_to_kopecks_rejects(bad):
    with pytest.raises(ValueError):
        to_kopecks(bad)


def test_to_kopecks_rejects_non_string():
    with pytest.raises(ValueError):
        to_kopecks(1)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [-1, True, 1.5, "5", None])
def test_to_value_rejects(bad):
    with pytest.raises(ValueError):
        to_value(bad)


@pytest.mark.parametrize("bad", [True, 1.5, "5", None])
def test_rub_text_rejects_non_int(bad):
    with pytest.raises(ValueError):
        rub_text(bad)
