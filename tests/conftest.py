import pytest
from helpers import make_prices

from rubl402.ledger import Ledger


@pytest.fixture
def ledger(tmp_path):
    led = Ledger(str(tmp_path / "ledger.db"))
    yield led
    led.close()


@pytest.fixture
def acc(ledger):
    return ledger.create_account("h")


@pytest.fixture
def prices():
    return make_prices()
