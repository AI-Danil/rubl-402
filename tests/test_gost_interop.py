"""ГОСТ Р 34.10-2012 и «Стрибог»: сверка с текстом стандартов и с независимой реализацией.

Без сети и без новых зависимостей. Векторы взяты из RFC и записаны жёстко:
- RFC 6986 (ГОСТ Р 34.11-2012), раздел 10: хэши «Стрибог-256» двух сообщений;
- RFC 7091 (ГОСТ Р 34.10-2012), раздел 7: пример подписи на 256-битной кривой;
- RFC 4357, раздел 11.4: параметры кривой CryptoPro-A, она же
  id-tc26-gost-3410-2012-256-paramSetB (RFC 9215, приложение C);
- вектор «движок»: ключ, сообщение и подпись, выданные OpenSSL 3.6.5 с gost-engine
  (коммит 6d625ce, `openssl dgst -md_gost12_256 -sign`), у которого свой код хэша и
  кривой, а не gostcrypto.

gostcrypto не сертифицированное средство криптозащиты; эти тесты проверяют
совпадение с опубликованными векторами, а не соответствие требованиям регулятора.

Порядок байт, как его принимают стандарт, КриптоПро и gost-engine:
- хэш «Стрибога» как строка байт читается в число с младшего байта (little-endian);
  RFC 6986 печатает число, то есть строку байт задом наперёд;
- открытый ключ в RFC 9215: x и y по 32 байта little-endian;
- подпись в RFC 9215: s || r, каждое big-endian.
"""

import hashlib

import pytest

from rubl402 import receipts

# ---- RFC 7091, раздел 7: тестовая кривая (a = 7) ---------------------------------
_T_P = 0x8000000000000000000000000000000000000000000000000000000000000431
_T_A = 7
_T_B = 0x5FBFF498AA938CE739B8E022FBAFEF40563F6E6A3472FC2A514C0CE9DAE23B7E
_T_M = 0x8000000000000000000000000000000150FE8A1892976154C59CFC193ACCF5B3
_T_Q = _T_M
_T_X = 0x2
_T_Y = 0x8E2A8A0E65147D4BD6316030E16D19C85C97F0A9CA267122B96ABBCEA7E8FC8
_T_D = 0x7A929ADE789BB9BE10ED359DD39A72C11B60961F49397EEE1D19CE9891EC3B28
_T_QX = 0x7F2B49E270DB6D90D8595BEC458B50C58585BA1D4E9B788F6689DBD8E56FD80B
_T_QY = 0x26F1B489D6701DD185C8413A977B3CBBAF64D1C593D26627DFFB101A87FF77DA
_T_E = 0x2DFBC1B372D89A1188C09C52E0EEC61FCE52032AB1022E8E67ECE6672B043EE5
_T_K = 0x77105C9B20BCD3122823C8CF6FCC7B956DE33814E95B7FE64FED924594DCEAB3
_T_R = 0x41AA28D2F1AB148280CD9ED56FEDA41974053554A42767B83AD043FD39DC0493
_T_S = 0x1456C64BA4642A1653C235A98A60249BCD6D3F746B631DF928014F6C5BF9C40

# ---- RFC 4357, раздел 11.4: CryptoPro-A = tc26 paramSetB -------------------------
_B_P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFD97
_B_A = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFD94
_B_B = 166
_B_Q = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF6C611070995AD10045841B09B761B893
_B_X = 1
_B_Y = 0x8D91E471E0989CDA27DF505A453F2B7635294F2DDF23E3B122ACC99C9E9F1E14

# ---- RFC 6986, раздел 10: сообщения и хэши ---------------------------------------
# RFC печатает и сообщение, и хэш числом: строка байт — это число задом наперёд.
_M1_NUMBER = (
    "32313039383736353433323130393837"
    "36353433323130393837363534333231"
    "30393837363534333231303938373635"
    "343332313039383736353433323130"
)
_H1_256 = "00557be5e584fd52a449b16b0251d05d27f94ab76cbaa6da890b59d8ef1e159d"
_M2_NUMBER = (
    "fbe2e5f0eee3c820fbeafaebef20fffb"
    "f0e1e0f0f520e0ed20e8ece0ebe5f0f2"
    "f120fff0eeec20f120faf2fee5e2202c"
    "e8f6f3ede220e8e6eee1e8f0f2d1202c"
    "e8f0f2e5e220e5d1"
)
_H2_256 = "508f7e553c06501d749a66fc28c6cac0b005746d97537fa85d9e40904efed29d"
_M1 = bytes.fromhex(_M1_NUMBER)[::-1]  # ASCII «012345678901…» длиной 63 байта
_M2 = bytes.fromhex(_M2_NUMBER)[::-1]

# ---- вектор gost-engine (paramSetB, ключ d, сообщение, подпись s || r) ------------
_E_D = bytes.fromhex("ad8b613b8ed421ce7a789664f809c64b6fb4631a1d2430b59e169d591158a1cc")
_E_PUB_LE = bytes.fromhex(  # как в RFC 9215: x little-endian || y little-endian
    "add6ca59af1be5b6483d01e0e30477acbfcc33feb1a6dd93a5b48f7b75721c17"
    "f65dbd7747a9ed2eb7335f31addb857f9b9a0b6fc54248b464396dc938d99c95"
)
_E_MSG = b'rubl402-receipt-v1\n{"amount_kop":12345,"note":"interop"}'
_E_DIGEST = bytes.fromhex(  # байты на выходе Стрибога, как их отдаёт openssl
    "8e7b62106d70a28e3dcd53d064be89b4259cf1bea3325154ba2e377907be2eac"
)
_E_SIG_S_R = bytes.fromhex(
    "5c9f33c04adac693e126ee4f773a35b44a805ecabae4036dadcf32c9ada1e080"
    "9964bca422b06989b905a053eea5577f9abf5fca98419c2a2568775561a90eb3"
)


# ---- независимая проверка по RFC 7091, раздел 6.2 (чистая арифметика кривой) ------
class _Curve:
    def __init__(self, p, a, b, q, x, y):
        self.p, self.a, self.b, self.q, self.g = p, a, b, q, (x, y)

    def add(self, p1, p2):
        if p1 is None:
            return p2
        if p2 is None:
            return p1
        (x1, y1), (x2, y2) = p1, p2
        if x1 == x2 and (y1 + y2) % self.p == 0:
            return None
        if p1 == p2:
            lam = (3 * x1 * x1 + self.a) * pow(2 * y1, -1, self.p) % self.p
        else:
            lam = (y2 - y1) * pow(x2 - x1, -1, self.p) % self.p
        x3 = (lam * lam - x1 - x2) % self.p
        return x3, (lam * (x1 - x3) - y1) % self.p

    def mul(self, k, point):
        result = None
        while k:
            if k & 1:
                result = self.add(result, point)
            point = self.add(point, point)
            k >>= 1
        return result

    def on_curve(self, point):
        x, y = point
        return (y * y - (x**3 + self.a * x + self.b)) % self.p == 0

    def verify(self, pub, e, r, s):
        """e уже число из хэша: порядок байт хэша решает вызывающий."""
        if not (0 < r < self.q and 0 < s < self.q) or not self.on_curve(pub):
            return False
        e = e % self.q or 1
        v = pow(e, -1, self.q)
        c = self.add(self.mul(s * v % self.q, self.g), self.mul(-r * v % self.q, pub))
        return c is not None and c[0] % self.q == r


_TEST = _Curve(_T_P, _T_A, _T_B, _T_Q, _T_X, _T_Y)
_PARAM_B = _Curve(_B_P, _B_A, _B_B, _B_Q, _B_X, _B_Y)


def _standard_e(digest: bytes) -> int:
    """Хэш — строка байт, число из неё читается с младшего байта."""
    return int.from_bytes(digest, "little")


def _verify_standard(pub_be: bytes, message: bytes, sig_r_s: bytes) -> bool:
    """Подпись в нашем виде (r || s, big-endian) по правилам стандарта."""
    pub = (int.from_bytes(pub_be[:32], "big"), int.from_bytes(pub_be[32:], "big"))
    r = int.from_bytes(sig_r_s[:32], "big")
    s = int.from_bytes(sig_r_s[32:], "big")
    digest = bytes(receipts._streebog(message))
    return _PARAM_B.verify(pub, _standard_e(digest), r, s)


def _swap_halves(raw: bytes) -> bytes:
    return raw[32:] + raw[:32]


def _test_curve_dict() -> dict:
    return {
        "p": _T_P,
        "a": _T_A,
        "b": _T_B,
        "m": _T_M,
        "q": _T_Q,
        "x": _T_X,
        "y": _T_Y,
    }


# ---- «Стрибог» ---------------------------------------------------------------------
@pytest.mark.parametrize(
    ("message", "rfc_number"), [(_M1, _H1_256), (_M2, _H2_256)], ids=["M1", "M2"]
)
def test_streebog_256_matches_rfc_6986(message, rfc_number):
    # RFC 6986 печатает хэш числом; строка байт на выходе функции — то же число
    # задом наперёд
    assert bytes(receipts._streebog(message)) == bytes.fromhex(rfc_number)[::-1]


# ---- пример из ГОСТ Р 34.10-2012 (RFC 7091, раздел 7) --------------------------------
def test_gostcrypto_reproduces_rfc_7091_example():
    import gostcrypto.gostsignature as gs

    gost = gs.new(gs.MODE_256, _test_curve_dict())
    d = bytearray(_T_D.to_bytes(32, "big"))
    public = bytes(gost.public_key_generate(bytearray(d)))
    assert public == _T_QX.to_bytes(32, "big") + _T_QY.to_bytes(32, "big")
    # в примере дан не текст, а готовое e: его и подаём вместо хэша
    signature = bytes(
        gost.sign(
            bytearray(d),
            bytearray(_T_E.to_bytes(32, "big")),
            bytearray(_T_K.to_bytes(32, "big")),
        )
    )
    assert signature == _T_R.to_bytes(32, "big") + _T_S.to_bytes(32, "big")
    assert gost.verify(
        bytearray(public),
        bytearray(_T_E.to_bytes(32, "big")),
        bytearray(signature),
    )


def test_independent_verifier_reproduces_rfc_7091_example():
    # сама проверка в этом файле должна сначала сойтись со стандартом
    assert _TEST.on_curve(_TEST.g)
    assert _TEST.mul(_T_D, _TEST.g) == (_T_QX, _T_QY)
    assert _TEST.verify((_T_QX, _T_QY), _T_E, _T_R, _T_S)
    assert not _TEST.verify((_T_QX, _T_QY), _T_E, _T_R, _T_S ^ 1)
    assert not _TEST.verify((_T_QX, _T_QY), _T_E + 1, _T_R, _T_S)


# ---- кривая и порядок байт ключа --------------------------------------------------------
def test_our_curve_is_cryptopro_a_aka_tc26_paramset_b():
    curve = receipts._GOST_CURVE
    assert (curve["p"], curve["a"], curve["b"], curve["q"]) == (
        _B_P,
        _B_A,
        _B_B,
        _B_Q,
    )
    assert (curve["x"], curve["y"]) == (_B_X, _B_Y)
    assert _PARAM_B.on_curve(_PARAM_B.g)
    assert _PARAM_B.mul(_B_Q, _PARAM_B.g) is None  # порядок точки — q


def test_public_key_is_big_endian_x_y_and_matches_gost_engine_little_endian():
    ours = bytes(receipts._gost().public_key_generate(bytearray(_E_D)))
    x_le, y_le = _E_PUB_LE[:32], _E_PUB_LE[32:]
    # у gost-engine и КриптоПро (RFC 9215) каждая координата little-endian,
    # у нас big-endian: те же числа, байты каждой половины перевёрнуты
    assert ours == x_le[::-1] + y_le[::-1]
    # и это действительно d * G на независимой арифметике
    point = _PARAM_B.mul(int.from_bytes(_E_D, "big"), _PARAM_B.g)
    assert ours == point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def test_streebog_matches_gost_engine_output_bytes():
    assert bytes(receipts._streebog(_E_MSG)) == _E_DIGEST


# ---- подпись: независимая проверка в обе стороны ------------------------------------------
def test_standard_signature_of_gost_engine_passes_independent_check():
    # сам вектор: подпись gost-engine (s || r) проходит проверку по стандарту
    r_s = _swap_halves(_E_SIG_S_R)
    assert _verify_standard(
        bytes(receipts._gost().public_key_generate(bytearray(_E_D))), _E_MSG, r_s
    )
    assert not _verify_standard(
        bytes(receipts._gost().public_key_generate(bytearray(_E_D))),
        _E_MSG + b" ",
        r_s,
    )


def test_independent_verifier_accepts_gostcrypto_signature_with_standard_digest():
    # контроль самой проверки: подпись, где хэш прочитан по стандарту
    # (little-endian), независимая проверка принимает
    gost = receipts._gost()
    digest = bytes(receipts._streebog(_E_MSG))
    k = receipts._scalar(hashlib.sha256(b"k").digest())
    signature = bytes(gost.sign(bytearray(_E_D), bytearray(digest[::-1]), k))
    pub = bytes(gost.public_key_generate(bytearray(_E_D)))
    assert _verify_standard(pub, _E_MSG, signature)


# Два теста ниже падали, пока хэш «Стрибога» шёл в gostcrypto как есть: библиотека
# читает его как число со старшего байта, стандарт, КриптоПро и gost-engine — с
# младшего, и подпись не проверялась ничем, кроме самой gostcrypto.


def test_our_signature_passes_independent_standard_check():
    signer = receipts.ReceiptSigner("s" * 40)
    message = receipts._message({"kop": 12345})
    signature = signer._sign_gost(message)
    assert _verify_standard(signer._public[receipts._GOST], message, signature)


def test_gost_engine_signature_passes_our_check():
    pub = bytes(receipts._gost().public_key_generate(bytearray(_E_D)))
    assert receipts._check_one(receipts._GOST, pub, _swap_halves(_E_SIG_S_R), _E_MSG)
