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


@pytest.fixture
def upstream():
    from fakes import FakeUpstream

    return FakeUpstream()


@pytest.fixture
def stub_cashier():
    from fakes import StubCashier

    return StubCashier()


@pytest.fixture
def gw(ledger, prices, upstream, stub_cashier):
    from rubl402.gateway import Gateway

    return Gateway(ledger, prices, upstream, stub_cashier)


@pytest.fixture
def acc_with_10000(ledger, acc):
    """Счёт с настоящим зачислением 100 ₽ через платёж, а не прямой записью."""
    from helpers import register_payment

    register_payment(ledger, acc, "pay-seed", 10000, "https://pay/seed")
    assert ledger.credit_payment("pay-seed", 10000) is True
    return acc


@pytest.fixture
def yk():
    from fakes import FakeYooKassa

    return FakeYooKassa()


@pytest.fixture
def clock():
    from helpers import Clock

    return Clock()


@pytest.fixture
def cashier(ledger, yk, clock):
    from helpers import make_cashier

    return make_cashier(ledger, yk, clock=clock)


@pytest.fixture
def notifier():
    from fakes import FakeNotifier

    return FakeNotifier()


@pytest.fixture
def auditor(ledger, yk, prices, notifier):
    from fakes import FakeLLM

    from rubl402.auditor import Auditor

    return Auditor(FakeLLM([("say", "ok")]), yk, ledger, prices, notifier)
