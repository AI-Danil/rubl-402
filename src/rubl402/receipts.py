"""Квитанция об оплате вызова, которую покупатель и продавец проверяют сами.

Подписей две, и действительна квитанция только при обеих. Ed25519 квантовый
компьютер подделает, ML-DSA-65 (FIPS 204) — нет; зато ML-DSA молода, и ошибка в ней
или в её реализации не должна обесценить квитанцию, пока цела классическая подпись.

Каждая квитанция содержит хэш предыдущей: вырезать или переписать запись в
середине журнала незаметно нельзя.

Это доказательство для разбора спора, а не юридически значимая подпись: ни один
из двух алгоритмов не ГОСТ.
"""

import base64
import hashlib
import json

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.mldsa import (
    MLDSA65PrivateKey,
    MLDSA65PublicKey,
)
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ALG = "Ed25519+ML-DSA-65"
META_KEY = "rubl402/receipt"
KEYS_PATH = "/.well-known/rubl402-receipt-keys.json"
MIN_SECRET = 32
# Входит в подписываемые байты: подпись квитанции нельзя выдать за подпись чего-то
# другого, сделанную тем же ключом. Смена формата — новая строка.
_CONTEXT = b"rubl402-receipt-v1"
_INFO = b"rubl402-receipt-keys-v1"
_ED, _ML = "ed25519", "ml-dsa-65"


def canonical(value: object) -> bytes:
    """Один и тот же объект — одни и те же байты, в каком бы порядке ни шли ключи."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def body_hash(body: dict) -> str:
    return digest(body)


def _message(body: dict) -> bytes:
    return _CONTEXT + b"\n" + canonical(body)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


class ReceiptSigner:
    """Оба ключа выводятся из одного секрета: хранить и переносить нужно только его."""

    def __init__(self, secret: str | None) -> None:
        if not isinstance(secret, str) or len(secret) < MIN_SECRET:
            raise ValueError(
                f"RECEIPT_SECRET_KEY: нужен секрет не короче {MIN_SECRET} знаков "
                "(например, `openssl rand -base64 48`)"
            )
        seed = HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=_INFO).derive(
            secret.encode("utf-8")
        )
        self._ed = Ed25519PrivateKey.from_private_bytes(seed[:32])
        self._ml = MLDSA65PrivateKey.from_seed_bytes(seed[32:])
        self._public = {
            _ED: self._ed.public_key().public_bytes_raw(),
            _ML: self._ml.public_key().public_bytes_raw(),
        }
        self.key_id = hashlib.sha256(self._public[_ED] + self._public[_ML]).hexdigest()[
            :16
        ]

    def __repr__(self) -> str:
        return f"ReceiptSigner({self.key_id})"

    def public_keys(self) -> dict:
        return {
            "alg": ALG,
            "key_id": self.key_id,
            "keys": {name: _b64(raw) for name, raw in self._public.items()},
        }

    def sign(self, body: dict) -> dict:
        message = _message(body)
        return {
            "body": body,
            "alg": ALG,
            "key_id": self.key_id,
            "signatures": {
                _ED: _b64(self._ed.sign(message)),
                _ML: _b64(self._ml.sign(message, _CONTEXT)),
            },
        }


def verify(receipt: object, keys: object) -> bool:
    """True только при обеих верных подписях. На мусоре — False, а не исключение."""
    try:
        body = receipt["body"]  # type: ignore[index]
        signatures = receipt["signatures"]  # type: ignore[index]
        public = keys["keys"]  # type: ignore[index]
        if not isinstance(body, dict):
            return False
        message = _message(body)
        ed_key = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public[_ED], validate=True)
        )
        ml_key = MLDSA65PublicKey.from_public_bytes(
            base64.b64decode(public[_ML], validate=True)
        )
        ed_key.verify(base64.b64decode(signatures[_ED], validate=True), message)
        ml_key.verify(
            base64.b64decode(signatures[_ML], validate=True), message, _CONTEXT
        )
    except (InvalidSignature, KeyError, TypeError, ValueError):
        return False
    return True


def check_chain(chain: list[dict], keys: dict) -> int | None:
    """Номер первой квитанции, на которой журнал расходится; None — журнал цел.

    Проверяются подписи, сплошная нумерация с единицы и ссылка на предыдущую.
    """
    prev = ""
    for expected, receipt in enumerate(chain, start=1):
        body = receipt.get("body") if isinstance(receipt, dict) else None
        if (
            not isinstance(body, dict)
            or body.get("seq") != expected
            or body.get("prev") != prev
            or not verify(receipt, keys)
        ):
            return expected
        prev = body_hash(body)
    return None
