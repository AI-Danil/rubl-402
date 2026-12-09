"""Квитанция об оплате вызова, которую покупатель и продавец проверяют сами.

Подписей три, и действительна квитанция только при всех. Ed25519 и ГОСТ 34.10-2012
квантовый компьютер подделает, ML-DSA-65 (FIPS 204) — нет; зато ML-DSA молода, и
ошибка в ней или в её реализации не должна обесценить квитанцию, пока целы
классические подписи. Подделка требует сломать все три сразу, поэтому слабость
любой одной реализации квитанцию не открывает.

Каждая квитанция содержит хэш предыдущей: вырезать или переписать запись в
середине журнала незаметно нельзя.

Это доказательство для разбора спора, а не юридически значимая подпись: алгоритмы
ГОСТ здесь исполняет обычная библиотека, а не сертифицированное средство защиты.
"""

import base64
import hashlib
import hmac
import json
from collections import OrderedDict

import gostcrypto.gosthash
import gostcrypto.gostsignature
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

ALG = "Ed25519+ML-DSA-65+GOST-34.10-2012-256"
META_KEY = "rubl402/receipt"
KEYS_PATH = "/.well-known/rubl402-receipt-keys.json"
MIN_SECRET = 32
# Входит в подписываемые байты: подпись квитанции нельзя выдать за подпись чего-то
# другого, сделанную тем же ключом. Смена формата — новая строка.
_CONTEXT = b"rubl402-receipt-v1"
_INFO = b"rubl402-receipt-keys-v1"
_ED, _ML, _GOST = "ed25519", "ml-dsa-65", "gost-34.10-2012-256"
# Набор подписей — ровно эти три, что бы ни стояло в списке ключей и в квитанции.
# Меньше — квитанцию «подписал» бы тот, кто сломал один алгоритм и убрал остальные
# из списка; лишнее имя — подпись, которую здесь проверить нечем.
_REQUIRED = frozenset({_ED, _ML, _GOST})
_ENVELOPE = frozenset({"body", "alg", "key_id", "signatures"})
_GOST_CURVE = gostcrypto.gostsignature.CURVES_R_1323565_1_024_2019[
    "id-tc26-gost-3410-2012-256-paramSetB"
]
_GOST_Q: int = _GOST_CURVE["q"]
_CACHE_SIZE = 512


def _gost():
    return gostcrypto.gostsignature.new(gostcrypto.gostsignature.MODE_256, _GOST_CURVE)


def _as_number(streebog: bytearray) -> bytearray:
    """Хэш в том виде, в каком его ждёт gostcrypto.

    Стандарт (и вслед за ним КриптоПро и gost-engine) читает байты «Стрибога» как
    число с младшего байта, а gostcrypto — со старшего. Без разворота подпись
    сходилась бы только сама с собой: ни одно другое средство её бы не приняло.
    Сверено запуском с gost-engine, тесты — в tests/test_gost_interop.py.
    """
    return bytearray(reversed(streebog))


def _streebog(message: bytes) -> bytearray:
    """ГОСТ 34.10 подписывает только хэш «Стрибог» (ГОСТ 34.11-2012)."""
    return bytearray(gostcrypto.gosthash.new("streebog256", data=message).digest())


def _scalar(raw: bytes) -> bytearray:
    """Число из [1, q-1]: ноль и значения от q ГОСТ не допускает."""
    return bytearray(
        (int.from_bytes(raw, "big") % (_GOST_Q - 1) + 1).to_bytes(32, "big")
    )


def canonical(value: object) -> bytes:
    """Один и тот же объект — одни и те же байты, в каком бы порядке ни шли ключи.

    NaN и Infinity — ValueError: в JSON их нет, и другой разборщик прочёл бы
    подписанные байты иначе или не прочёл бы вовсе.
    """
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _no_floats(value: object) -> None:
    """В теле квитанции дробей нет: деньги — целые копейки, остальное — строки.
    Дробь разные языки печатают по-разному (500.0, 5e2), и подпись под ней
    перестала бы сходиться у проверяющего не на Python."""
    if isinstance(value, float):
        # ValueError, как у NaN в canonical: проверка ловит один вид отказа
        raise ValueError(  # noqa: TRY004
            "в теле квитанции не может быть дробного числа"
        )
    if isinstance(value, dict):
        for item in value.values():
            _no_floats(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _no_floats(item)


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def body_hash(body: dict) -> str:
    return digest(body)


def _message(body: dict) -> bytes:
    _no_floats(body)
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
        # у каждой подписи свои 32 байта: утечка одного ключа не раскрывает другие
        seed = HKDF(algorithm=hashes.SHA256(), length=96, salt=None, info=_INFO).derive(
            secret.encode("utf-8")
        )
        self._ed = Ed25519PrivateKey.from_private_bytes(seed[:32])
        self._ml = MLDSA65PrivateKey.from_seed_bytes(seed[32:64])
        self._gost = _scalar(seed[64:])
        self._public = {
            _ED: self._ed.public_key().public_bytes_raw(),
            _ML: self._ml.public_key().public_bytes_raw(),
            _GOST: bytes(_gost().public_key_generate(bytearray(self._gost))),
        }
        self.key_id = hashlib.sha256(
            b"".join(self._public[name] for name in (_ED, _ML, _GOST))
        ).hexdigest()[:16]

    def __repr__(self) -> str:
        return f"ReceiptSigner({self.key_id})"

    def public_keys(self) -> dict:
        return {
            "alg": ALG,
            "key_id": self.key_id,
            "keys": {name: _b64(raw) for name, raw in self._public.items()},
        }

    def sign(self, body: dict) -> dict:
        # копия: квитанция не должна меняться, когда вызывающий правит свой словарь
        body = json.loads(canonical(body))
        message = _message(body)
        return {
            "body": body,
            "alg": ALG,
            "key_id": self.key_id,
            "signatures": {
                _ED: _b64(self._ed.sign(message)),
                _ML: _b64(self._ml.sign(message, _CONTEXT)),
                _GOST: _b64(self._sign_gost(message)),
            },
        }

    def _sign_gost(self, message: bytes) -> bytes:
        """Число k выводится из ключа и сообщения, а не из генератора случайных
        чисел: повтор k на разных сообщениях раскрывает ключ, а так он невозможен."""
        streebog = _streebog(message)
        k = _scalar(
            hmac.new(bytes(self._gost), bytes(streebog), hashlib.sha256).digest()
        )
        # библиотека затирает переданный ключ нулями, поэтому отдаём копию
        return bytes(_gost().sign(bytearray(self._gost), _as_number(streebog), k))


def _check_one(name: str, public: bytes, signature: bytes, message: bytes) -> bool:
    try:
        if name == _ED:
            Ed25519PublicKey.from_public_bytes(public).verify(signature, message)
            return True
        if name == _ML:
            MLDSA65PublicKey.from_public_bytes(public).verify(
                signature, message, _CONTEXT
            )
            return True
        if name == _GOST:
            return bool(
                _gost().verify(
                    bytearray(public),
                    _as_number(_streebog(message)),
                    bytearray(signature),
                )
            )
    except (InvalidSignature, ValueError, TypeError):
        return False
    except Exception:  # noqa: BLE001 - библиотека ГОСТ на мусоре бросает своё
        return False
    return False  # неизвестный алгоритм проверить нечем


def verify_detail(receipt: object, keys: object) -> dict[str, bool]:
    """Исход по каждой подписи из списка ключей. Пустой словарь — проверять нечего."""
    try:
        body = receipt["body"]  # type: ignore[index]
        signatures = receipt["signatures"]  # type: ignore[index]
        public = keys["keys"]  # type: ignore[index]
        if (
            not isinstance(body, dict)
            or not isinstance(signatures, dict)
            or not isinstance(public, dict)
        ):
            return {}
        message = _message(body)
    except (KeyError, TypeError, ValueError):
        return {}
    result = {}
    for name, key in public.items():
        try:
            result[name] = _check_one(
                name,
                base64.b64decode(key, validate=True),
                base64.b64decode(signatures[name], validate=True),
                message,
            )
        except (KeyError, TypeError, ValueError):
            result[name] = False
    return result


def verify(receipt: object, keys: object) -> bool:
    """True, только если в квитанции и в списке ключей ровно три известных
    алгоритма, все три подписи верны, а alg и key_id квитанции совпадают со
    списком ключей. На мусоре — False, а не исключение.

    Конверт (alg, key_id, посторонние поля) подписью не покрыт, поэтому сверяется
    явно: иначе к верным подписям можно приписать «alg: none» или примечание, и
    читающий квитанцию принял бы приписанное за заверенное.
    """
    if not isinstance(receipt, dict) or not isinstance(keys, dict):
        return False
    if receipt.keys() != _ENVELOPE:
        return False
    if receipt["alg"] != ALG or keys.get("alg") != ALG:
        return False
    key_id = keys.get("key_id")
    if not isinstance(key_id, str) or not key_id or receipt["key_id"] != key_id:
        return False
    signatures, public = receipt["signatures"], keys.get("keys")
    if not isinstance(signatures, dict) or not isinstance(public, dict):
        return False
    if signatures.keys() != _REQUIRED or public.keys() != _REQUIRED:
        return False
    detail = verify_detail(receipt, keys)
    return detail.keys() == _REQUIRED and all(detail.values())


_verified: OrderedDict[str, bool] = OrderedDict()


def verify_cached(receipt: dict, keys: dict) -> bool:
    """То же, что verify, но повторный показ той же квитанции не считает подписи
    заново: проверка ГОСТ на чистом Python занимает десятки миллисекунд. Ключ кеша —
    квитанция целиком и ключи, поэтому изменённая квитанция проверяется снова."""
    try:
        mark = digest([receipt, keys])
    except (TypeError, ValueError):  # NaN и прочее, чего в JSON нет
        return False
    if mark in _verified:
        _verified.move_to_end(mark)
        return _verified[mark]
    result = _verified[mark] = verify(receipt, keys)
    while len(_verified) > _CACHE_SIZE:
        _verified.popitem(last=False)
    return result


def check_chain(
    chain: list[dict], keys: dict, expected_gateway: str | None = None
) -> int | None:
    """Номер первой квитанции, на которой журнал расходится; None — журнал цел.

    Проверяются подписи, сплошная нумерация с единицы, ссылка на предыдущую и то,
    что все квитанции выданы одним шлюзом. В сервисе ключ у продавцов общий, так
    что подписи и связи у журнала соседа верны: без сверки метки его можно
    подложить целиком. expected_gateway — метка шлюза, чей это журнал
    (Ledger.gateway_tag()); без неё проверяется только единство метки.
    """
    prev = ""
    gateway = expected_gateway
    for expected, receipt in enumerate(chain, start=1):
        body = receipt.get("body") if isinstance(receipt, dict) else None
        if (
            not isinstance(body, dict)
            or body.get("seq") != expected
            or body.get("prev") != prev
            or not verify(receipt, keys)
        ):
            return expected
        if expected == 1 and expected_gateway is None:
            gateway = body.get("gateway")
        if body.get("gateway") != gateway:
            return expected
        prev = body_hash(body)
    return None
