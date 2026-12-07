"""Секрет сервиса, шифрование токенов, пароли, сессии и control.db."""

from datetime import UTC, datetime, timedelta

import pytest

from rubl402.saas.crypto import (
    TokenBox,
    hash_password,
    require_secret,
    verify_password,
)
from rubl402.saas.store import SESSION_TTL, ControlDB

SECRET = "s" * 32
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
TOKEN = "yk-token-1"  # заглушка короче 16 знаков


@pytest.mark.parametrize("raw", [None, "", "x" * 31, " " * 5])
def test_short_or_missing_secret_is_refused(raw):
    with pytest.raises(ValueError, match="SAAS_SECRET_KEY"):
        require_secret(raw)
    with pytest.raises(ValueError):
        TokenBox(raw or "")


def test_token_box_roundtrip_and_context_binding():
    box = TokenBox(SECRET)
    sealed = box.seal(TOKEN, "1:yookassa")
    assert TOKEN not in sealed
    assert box.open(sealed, "1:yookassa") == TOKEN
    # шифртекст одного поля нельзя подложить в другое поле или другому продавцу
    assert box.open(sealed, "1:upstream") is None
    assert box.open(sealed, "2:yookassa") is None
    assert TokenBox("t" * 32).open(sealed, "1:yookassa") is None
    assert box.open("не base64!", "1:yookassa") is None
    assert box.open(sealed[:-4], "1:yookassa") is None
    assert box.seal(TOKEN, "c") != box.seal(TOKEN, "c")  # свой nonce каждый раз
    assert TOKEN not in repr(box)


def test_password_hash_is_salted_and_verifies():
    one, two = hash_password("correct horse"), hash_password("correct horse")
    assert one != two and "correct horse" not in one
    assert verify_password("correct horse", one)
    assert not verify_password("correct horsf", one)
    assert not verify_password("correct horse", "мусор")
    assert not verify_password("correct horse", "md5$1$1$1$AA==$AA==")


@pytest.fixture
def db(tmp_path):
    control = ControlDB(tmp_path / "control.db", TokenBox(SECRET))
    yield control
    control.close()


def test_duplicate_email_is_refused_and_creates_one_gateway(db):
    first = db.create_seller("a@example.com", hash_password("password-1"), NOW)
    assert first is not None
    assert db.create_seller("a@example.com", hash_password("password-2"), NOW) is None
    gateway = db.gateway(first)
    assert len(gateway.slug) >= 12 and gateway.mode == "test"
    assert db.gateway_by_slug(gateway.slug).seller_id == first
    assert db.gateway_by_slug("net-takogo") is None


def test_slugs_differ_between_sellers(db):
    ids = [db.create_seller(f"{i}@example.com", "h", NOW) for i in range(5)]
    assert len({db.gateway(i).slug for i in ids}) == 5


def test_session_stores_only_hash_and_expires(db):
    seller = db.create_seller("a@example.com", "h", NOW)
    token, csrf = db.create_session(seller, NOW)
    raw = (db._db.execute("SELECT token_hash FROM sessions").fetchone())[0]
    assert raw != token and token not in raw
    assert db.session(token, NOW).seller_id == seller
    assert db.session(token, NOW).csrf == csrf
    assert db.session(token + "x", NOW) is None
    assert db.session(None, NOW) is None
    assert db.session(token, NOW + SESSION_TTL + timedelta(seconds=1)) is None
    db.end_session(token)
    assert db.session(token, NOW) is None


def test_tokens_are_stored_encrypted_in_the_file(db, tmp_path):
    seller = db.create_seller("a@example.com", "h", NOW)
    db.save_server(seller, "https://example.com/mcp", "up-token-1", "Лавка", NOW)
    db.save_payment(seller, "yookassa", TOKEN, NOW)
    gateway = db.gateway(seller)
    assert db.upstream_token(gateway) == "up-token-1"
    assert db.yookassa_token(gateway) == TOKEN
    assert TOKEN not in repr(gateway) and "up-token-1" not in repr(gateway)
    db._db.execute("PRAGMA wal_checkpoint(FULL)")
    blob = b"".join(p.read_bytes() for p in tmp_path.glob("control.db*"))
    assert TOKEN.encode() not in blob and b"up-token-1" not in blob
    assert gateway.yookassa_token_saved_at


def test_empty_token_input_keeps_saved_token_and_none_keeps_server_token(db):
    seller = db.create_seller("a@example.com", "h", NOW)
    db.save_server(seller, "https://example.com/mcp", "up-token-1", "", NOW)
    db.save_payment(seller, "yookassa", TOKEN, NOW)
    db.save_server(seller, "https://example.com/mcp", None, "", NOW)
    db.save_payment(seller, "test", None, NOW)
    gateway = db.gateway(seller)
    assert db.upstream_token(gateway) == "up-token-1"
    assert db.yookassa_token(gateway) == TOKEN and gateway.mode == "test"
    db.save_server(seller, "https://example.com/mcp", "", "", NOW)
    assert db.upstream_token(db.gateway(seller)) == ""
    with pytest.raises(ValueError):
        db.save_payment(seller, "bitcoin", None, NOW)


def test_wrong_secret_does_not_open_tokens(db, tmp_path):
    seller = db.create_seller("a@example.com", "h", NOW)
    db.save_payment(seller, "yookassa", TOKEN, NOW)
    other = ControlDB(tmp_path / "control.db", TokenBox("z" * 32))
    try:
        with pytest.raises(ValueError, match="SAAS_SECRET_KEY"):
            other.yookassa_token(other.gateway(seller))
    finally:
        other.close()
