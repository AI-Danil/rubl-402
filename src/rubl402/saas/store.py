"""control.db: продавцы, сессии и шлюзы. Журнал денег здесь не хранится."""

import hashlib
import secrets
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from rubl402.saas.crypto import TokenBox

SESSION_TTL = timedelta(days=7)
SLUG_LEN = 16
_SLUG_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
MODES = ("test", "yookassa", "prodamus")

_GATEWAY_COLUMNS = """
        seller_id INTEGER PRIMARY KEY REFERENCES sellers(id),
        slug TEXT NOT NULL UNIQUE,
        upstream_url TEXT NOT NULL DEFAULT '',
        upstream_token_enc TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL DEFAULT 'test' CHECK (mode IN ('test', 'yookassa', 'prodamus')),
        yookassa_token_enc TEXT NOT NULL DEFAULT '',
        yookassa_token_saved_at TEXT NOT NULL DEFAULT '',
        seller_name TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        prodamus_form_url TEXT NOT NULL DEFAULT '',
        prodamus_secret_enc TEXT NOT NULL DEFAULT '',
        prodamus_saved_at TEXT NOT NULL DEFAULT ''
    """
_OLD_COLUMNS = (
    "seller_id, slug, upstream_url, upstream_token_enc, mode, yookassa_token_enc, "
    "yookassa_token_saved_at, seller_name, updated_at"
)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS sellers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT NOT NULL UNIQUE CHECK (email = lower(email)),
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        seller_id INTEGER NOT NULL REFERENCES sellers(id),
        csrf TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS gateways ({_GATEWAY_COLUMNS})""",
)


@dataclass
class Gateway:
    seller_id: int
    slug: str
    upstream_url: str
    mode: str
    seller_name: str
    yookassa_token_saved_at: str
    updated_at: str
    # шифртексты не попадают в repr и логи
    upstream_token_enc: str = field(default="", repr=False)
    yookassa_token_enc: str = field(default="", repr=False)
    prodamus_form_url: str = ""
    prodamus_saved_at: str = ""
    prodamus_secret_enc: str = field(default="", repr=False)


@dataclass
class Session:
    seller_id: int
    csrf: str = field(repr=False)


def _ts(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ControlDB:
    def __init__(self, path: Path, box: TokenBox) -> None:
        self._box = box
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            str(path), timeout=3, isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        for statement in _SCHEMA:
            self._db.execute(statement)
        self._migrate()
        path.chmod(0o600)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _migrate(self) -> None:
        """Таблица gateways старого вида пересобирается: в CHECK режима нет prodamus.

        SQLite не меняет CHECK на месте. Данные переносятся как есть, новые
        столбцы остаются пустыми.
        """
        with self._lock:
            sql = self._db.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'gateways'"
            ).fetchone()["sql"]
            if "prodamus" in sql:
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("ALTER TABLE gateways RENAME TO gateways_old")
                self._db.execute(f"CREATE TABLE gateways ({_GATEWAY_COLUMNS})")
                self._db.execute(
                    f"INSERT INTO gateways({_OLD_COLUMNS}) "
                    f"SELECT {_OLD_COLUMNS} FROM gateways_old"
                )
                self._db.execute("DROP TABLE gateways_old")
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    # --- продавцы и сессии ---------------------------------------------------

    def create_seller(
        self, email: str, password_hash: str, now: datetime
    ) -> int | None:
        """None — такая почта уже есть. Шлюз с постоянным адресом создаётся сразу."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    "INSERT INTO sellers(email, password_hash, created_at) VALUES (?,?,?)",
                    (email, password_hash, _ts(now)),
                )
                slug = "".join(secrets.choice(_SLUG_ALPHABET) for _ in range(SLUG_LEN))
                self._db.execute(
                    "INSERT INTO gateways(seller_id, slug, updated_at) VALUES (?,?,?)",
                    (cur.lastrowid, slug, _ts(now)),
                )
                self._db.execute("COMMIT")
            except sqlite3.IntegrityError:
                self._db.execute("ROLLBACK")
                return None
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return cur.lastrowid

    def seller_by_email(self, email: str) -> tuple[int, str] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, password_hash FROM sellers WHERE email = ?", (email,)
            ).fetchone()
        return None if row is None else (row["id"], row["password_hash"])

    def seller_email(self, seller_id: int) -> str:
        with self._lock:
            row = self._db.execute(
                "SELECT email FROM sellers WHERE id = ?", (seller_id,)
            ).fetchone()
        return row["email"]

    def create_session(self, seller_id: int, now: datetime) -> tuple[str, str]:
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self._lock:
            self._db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_ts(now),))
            self._db.execute(
                "INSERT INTO sessions(token_hash, seller_id, csrf, expires_at) "
                "VALUES (?,?,?,?)",
                (_hash_token(token), seller_id, csrf, _ts(now + SESSION_TTL)),
            )
        return token, csrf

    def session(self, token: str | None, now: datetime) -> Session | None:
        if not token:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT seller_id, csrf FROM sessions "
                "WHERE token_hash = ? AND expires_at > ?",
                (_hash_token(token), _ts(now)),
            ).fetchone()
        return None if row is None else Session(row["seller_id"], row["csrf"])

    def end_session(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._db.execute(
                    "DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),)
                )

    # --- шлюзы ---------------------------------------------------------------

    def gateway(self, seller_id: int) -> Gateway:
        return self._gateway("seller_id", seller_id)

    def gateway_by_slug(self, slug: str) -> Gateway | None:
        return self._gateway("slug", slug, missing_ok=True)

    def _gateway(self, column: str, value, missing_ok: bool = False) -> Gateway | None:
        with self._lock:
            row = self._db.execute(
                f"SELECT * FROM gateways WHERE {column} = ?",
                (value,),
            ).fetchone()
        if row is None:
            if missing_ok:
                return None
            raise KeyError(value)
        data = dict(row)
        return Gateway(
            seller_id=data["seller_id"],
            slug=data["slug"],
            upstream_url=data["upstream_url"],
            mode=data["mode"],
            seller_name=data["seller_name"],
            yookassa_token_saved_at=data["yookassa_token_saved_at"],
            updated_at=data["updated_at"],
            upstream_token_enc=data["upstream_token_enc"],
            yookassa_token_enc=data["yookassa_token_enc"],
            prodamus_form_url=data["prodamus_form_url"],
            prodamus_saved_at=data["prodamus_saved_at"],
            prodamus_secret_enc=data["prodamus_secret_enc"],
        )

    def upstream_token(self, gw: Gateway) -> str:
        return self._open(gw.upstream_token_enc, gw.seller_id, "upstream")

    def yookassa_token(self, gw: Gateway) -> str:
        return self._open(gw.yookassa_token_enc, gw.seller_id, "yookassa")

    def prodamus_secret(self, gw: Gateway) -> str:
        return self._open(gw.prodamus_secret_enc, gw.seller_id, "prodamus")

    def _open(self, sealed: str, seller_id: int, field_name: str) -> str:
        if not sealed:
            return ""
        plain = self._box.open(sealed, f"{seller_id}:{field_name}")
        if plain is None:
            raise ValueError("токен не читается: изменился SAAS_SECRET_KEY или база")
        return plain

    def save_server(
        self,
        seller_id: int,
        url: str,
        token: str | None,
        seller_name: str,
        now: datetime,
    ) -> None:
        """token=None оставляет прежний токен сервера, пустая строка стирает."""
        sets, params = (
            ["upstream_url = ?", "seller_name = ?", "updated_at = ?"],
            [
                url,
                seller_name,
                _ts(now),
            ],
        )
        if token is not None:
            sets.append("upstream_token_enc = ?")
            params.append(
                self._box.seal(token, f"{seller_id}:upstream") if token else ""
            )
        self._update(seller_id, sets, params)

    def save_payment(
        self,
        seller_id: int,
        mode: str,
        yookassa_token: str | None,
        now: datetime,
        *,
        prodamus_form_url: str | None = None,
        prodamus_secret: str | None = None,
    ) -> None:
        if mode not in MODES:
            raise ValueError("режим оплаты")
        sets, params = ["mode = ?", "updated_at = ?"], [mode, _ts(now)]
        if prodamus_form_url is not None:
            sets.append("prodamus_form_url = ?")
            params.append(prodamus_form_url)
        if prodamus_secret:
            sets += ["prodamus_secret_enc = ?", "prodamus_saved_at = ?"]
            params += [
                self._box.seal(prodamus_secret, f"{seller_id}:prodamus"),
                _ts(now),
            ]
        if yookassa_token:
            sets += ["yookassa_token_enc = ?", "yookassa_token_saved_at = ?"]
            params += [
                self._box.seal(yookassa_token, f"{seller_id}:yookassa"),
                _ts(now),
            ]
        self._update(seller_id, sets, params)

    def _update(self, seller_id: int, sets: list[str], params: list) -> None:
        with self._lock:
            self._db.execute(
                f"UPDATE gateways SET {', '.join(sets)} WHERE seller_id = ?",
                (*params, seller_id),
            )
