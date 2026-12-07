"""Секрет сервиса, шифрование токенов продавцов и пароли.

Токены ЮKassa и сервера продавца лежат в control.db только шифртекстом. Пустой
или короткий SAAS_SECRET_KEY не означает «без шифрования»: запуск отклоняется.
"""

import base64
import hashlib
import hmac
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MIN_SECRET = 32
MIN_PASSWORD = 10
MAX_PASSWORD = 200
_NONCE = 12
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1
_INFO = b"rubl402-saas-token-box-v1"


def require_secret(raw: str | None) -> str:
    if raw is None or len(raw) < MIN_SECRET:
        raise ValueError(
            f"SAAS_SECRET_KEY: нужен секрет не короче {MIN_SECRET} знаков "
            "(например, `openssl rand -base64 48`)"
        )
    return raw


class TokenBox:
    """AES-GCM; ключ выводится из секрета сервиса через HKDF."""

    def __init__(self, secret: str) -> None:
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO).derive(
            require_secret(secret).encode("utf-8")
        )
        self._aes = AESGCM(key)

    def __repr__(self) -> str:
        return "TokenBox(…)"

    def seal(self, plain: str, context: str) -> str:
        """context (продавец и поле) входит в проверяемые данные: шифртекст
        одного поля нельзя подложить в другое."""
        nonce = os.urandom(_NONCE)
        blob = self._aes.encrypt(nonce, plain.encode("utf-8"), context.encode())
        return base64.b64encode(nonce + blob).decode("ascii")

    def open(self, sealed: str, context: str) -> str | None:
        """None — шифртекст повреждён, подменён или секрет сервиса другой."""
        try:
            raw = base64.b64decode(sealed, validate=True)
            return self._aes.decrypt(
                raw[:_NONCE], raw[_NONCE:], context.encode()
            ).decode("utf-8")
        except (ValueError, InvalidTag):
            return None


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P
    )
    b64 = base64.b64encode
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt).decode()}${b64(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
        )
    except ValueError:
        return False
    return scheme == "scrypt" and hmac.compare_digest(actual, expected)


# Для неизвестной почты считаем настоящий scrypt: по времени ответа нельзя
# отличить «нет такой почты» от «неверный пароль».
_DUMMY = hash_password(secrets.token_urlsafe(12))


def burn_password_time(password: str) -> None:
    verify_password(password, _DUMMY)
