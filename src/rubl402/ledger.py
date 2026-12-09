"""Журнал: счета, записи, платежи, возвраты, согласования, очередь уведомлений.

Записи `entries` только добавляются (триггеры запрещают UPDATE и DELETE); баланс
счёта — сумма записей. Признак «списание ещё открыто» живёт в отдельной таблице
`open_charges`, чтобы сами записи оставались неизменными. Все инварианты
(знак суммы по виду записи, один открытый платёж на счёт, одно зачисление на
платёж, уникальность идентификатора платежа по двум столбцам) держит база;
блокировка потоков здесь — только удобство одного соединения.
"""

import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from rubl402.receipts import body_hash

MAX_TEXT = 2000
RETENTION = timedelta(days=30)
NOTIFICATION_RETENTION = timedelta(days=90)  # сырые уведомления дольше событий
_TAG_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash TEXT NOT NULL UNIQUE,
    revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    payment_id TEXT UNIQUE,
    url TEXT,
    status TEXT NOT NULL CHECK (status IN ('creating','pending','succeeded','canceled','failed')),
    credited INTEGER NOT NULL DEFAULT 0 CHECK (credited IN (0, 1)),
    kind TEXT NOT NULL DEFAULT 'payment' CHECK (kind IN ('payment','invoice')),
    paid_payment_id TEXT UNIQUE,
    created_at TEXT NOT NULL,
    credited_at TEXT,
    last_checked TEXT,
    check_failures INTEGER NOT NULL DEFAULT 0,
    CHECK (credited = 0 OR status = 'succeeded'),
    CHECK (status != 'creating' OR payment_id IS NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_payment_per_account
    ON payments(account_id) WHERE status IN ('creating', 'pending');
CREATE TRIGGER IF NOT EXISTS payment_ids_insert BEFORE INSERT ON payments
WHEN (NEW.payment_id IS NOT NULL AND (NEW.payment_id = NEW.paid_payment_id
        OR EXISTS (SELECT 1 FROM payments WHERE paid_payment_id = NEW.payment_id)))
  OR (NEW.paid_payment_id IS NOT NULL
        AND EXISTS (SELECT 1 FROM payments WHERE payment_id = NEW.paid_payment_id))
BEGIN SELECT RAISE(ABORT, 'payment id already used'); END;
CREATE TRIGGER IF NOT EXISTS payment_ids_update BEFORE UPDATE OF payment_id, paid_payment_id ON payments
WHEN (NEW.payment_id IS NOT NULL AND (NEW.payment_id = NEW.paid_payment_id
        OR EXISTS (SELECT 1 FROM payments WHERE paid_payment_id = NEW.payment_id AND row_id != NEW.row_id)))
  OR (NEW.paid_payment_id IS NOT NULL
        AND EXISTS (SELECT 1 FROM payments WHERE payment_id = NEW.paid_payment_id AND row_id != NEW.row_id))
BEGIN SELECT RAISE(ABORT, 'payment id already used'); END;
CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    refund_id TEXT NOT NULL UNIQUE,
    payment_row INTEGER NOT NULL REFERENCES payments(row_id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    debt INTEGER NOT NULL CHECK (debt >= 0 AND debt <= amount),
    applied_after_entry INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
    nonce TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    kind TEXT NOT NULL CHECK (kind IN
        ('topup','charge','reversal','refund','compensation','debt_repayment')),
    amount INTEGER NOT NULL,
    tool TEXT,
    payment_row INTEGER REFERENCES payments(row_id),
    refund_id TEXT REFERENCES refunds(refund_id),
    charge_ref INTEGER REFERENCES entries(id),
    approval_id INTEGER REFERENCES approvals(id),
    reason TEXT,
    created_at TEXT NOT NULL,
    CHECK ((kind IN ('topup','reversal','compensation') AND amount > 0)
        OR (kind IN ('charge','refund','debt_repayment') AND amount < 0)),
    CHECK (kind != 'topup' OR payment_row IS NOT NULL),
    CHECK (kind NOT IN ('refund','debt_repayment') OR refund_id IS NOT NULL),
    CHECK (kind != 'reversal' OR charge_ref IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS entries_by_account ON entries(account_id, kind, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS one_topup_per_payment
    ON entries(payment_row) WHERE kind = 'topup';
CREATE UNIQUE INDEX IF NOT EXISTS one_reversal_per_charge
    ON entries(charge_ref) WHERE kind = 'reversal';
CREATE UNIQUE INDEX IF NOT EXISTS one_refund_entry_per_refund
    ON entries(refund_id) WHERE kind = 'refund';
CREATE UNIQUE INDEX IF NOT EXISTS one_compensation_per_approval
    ON entries(approval_id) WHERE approval_id IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS entries_no_update BEFORE UPDATE ON entries
BEGIN SELECT RAISE(ABORT, 'ledger entries are append-only'); END;
CREATE TRIGGER IF NOT EXISTS entries_no_delete BEFORE DELETE ON entries
BEGIN SELECT RAISE(ABORT, 'ledger entries are append-only'); END;
CREATE TABLE IF NOT EXISTS receipts (
    seq INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL UNIQUE REFERENCES entries(id),
    hash TEXT NOT NULL,
    receipt TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS receipts_no_update BEFORE UPDATE ON receipts
BEGIN SELECT RAISE(ABORT, 'receipts are append-only'); END;
CREATE TRIGGER IF NOT EXISTS receipts_no_delete BEFORE DELETE ON receipts
BEGIN SELECT RAISE(ABORT, 'receipts are append-only'); END;
CREATE TABLE IF NOT EXISTS anchors (
    seq INTEGER PRIMARY KEY REFERENCES receipts(seq),
    hash TEXT NOT NULL,
    calendar TEXT NOT NULL,
    proof BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS anchors_no_update BEFORE UPDATE ON anchors
BEGIN SELECT RAISE(ABORT, 'anchors are append-only'); END;
CREATE TRIGGER IF NOT EXISTS anchors_no_delete BEFORE DELETE ON anchors
BEGIN SELECT RAISE(ABORT, 'anchors are append-only'); END;
CREATE TABLE IF NOT EXISTS anchor_upgrades (
    seq INTEGER PRIMARY KEY REFERENCES anchors(seq),
    height INTEGER NOT NULL CHECK (height >= 0),
    proof BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS anchor_upgrades_no_update
BEFORE UPDATE ON anchor_upgrades
BEGIN SELECT RAISE(ABORT, 'anchor upgrades are append-only'); END;
CREATE TRIGGER IF NOT EXISTS anchor_upgrades_no_delete
BEFORE DELETE ON anchor_upgrades
BEGIN SELECT RAISE(ABORT, 'anchor upgrades are append-only'); END;
CREATE TABLE IF NOT EXISTS open_charges (
    entry_id INTEGER PRIMARY KEY REFERENCES entries(id)
);
CREATE TABLE IF NOT EXISTS notes (
    kind TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS deferred (
    kind TEXT NOT NULL, key TEXT NOT NULL, data TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL, last_try TEXT, failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS marks (name TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    approval_id INTEGER REFERENCES approvals(id),
    state INTEGER NOT NULL DEFAULT 0 CHECK (state IN (0, 1, 2)),
    failures INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL, text TEXT NOT NULL, account_id INTEGER, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_kind ON events(kind, id);
CREATE TABLE IF NOT EXISTS provider_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    source TEXT NOT NULL,
    sign TEXT NOT NULL,
    body BLOB NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS provider_notifications_no_update BEFORE UPDATE ON provider_notifications
BEGIN SELECT RAISE(ABORT, 'notifications are append-only'); END;
CREATE TRIGGER IF NOT EXISTS provider_notifications_no_early_delete BEFORE DELETE ON provider_notifications
WHEN substr(replace(OLD.received_at, 'T', ' '), 1, 19) > datetime('now', '-90 days')
BEGIN SELECT RAISE(ABORT, 'notifications are append-only'); END;
CREATE TABLE IF NOT EXISTS mcp_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL, tool TEXT NOT NULL, args TEXT NOT NULL,
    ok INTEGER NOT NULL, summary TEXT NOT NULL, created_at TEXT NOT NULL
);
"""


class InsufficientFunds(Exception):
    pass


class PaymentInProgress(Exception):
    """У счёта уже есть незакрытый платёж (creating или pending)."""


@dataclass
class Payment:
    row_id: int
    account_id: int
    amount: int
    payment_id: str | None
    url: str | None
    status: str
    credited: bool
    kind: str
    paid_payment_id: str | None
    created_at: datetime
    credited_at: datetime | None = None
    last_checked: datetime | None = None
    check_failures: int = 0


class RefundOutcome(NamedTuple):
    status: str
    debt: int
    reason: str


@dataclass
class ApprovalOutcome:
    applied: bool
    approved: bool
    payload: dict | None
    reason: str = ""


def _now() -> datetime:
    return datetime.now(UTC)


def _ts(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("время должно быть с часовым поясом")
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _dt(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def _check_amount(amount: object) -> int:
    if type(amount) is not int or amount <= 0:
        raise ValueError("сумма должна быть целым числом копеек больше нуля")
    return amount


def _payment(row: sqlite3.Row) -> Payment:
    return Payment(
        row_id=row["row_id"],
        account_id=row["account_id"],
        amount=row["amount"],
        payment_id=row["payment_id"],
        url=row["url"],
        status=row["status"],
        credited=bool(row["credited"]),
        kind=row["kind"],
        paid_payment_id=row["paid_payment_id"],
        created_at=_dt(row["created_at"]),
        credited_at=_dt(row["credited_at"]),
        last_checked=_dt(row["last_checked"]),
        check_failures=row["check_failures"],
    )


class Ledger:
    def __init__(self, path: str) -> None:
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            path, timeout=3, isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA busy_timeout=3000")
            # executescript коммитит сам, поэтому схема идёт по одному оператору
            for statement in _split_script(_SCHEMA):
                self._db.execute(statement)
            self.purge_old()
        except BaseException:
            self._db.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- служебное ---------------------------------------------------------

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def purge_old(self) -> None:
        border = _ts(_now() - RETENTION)
        with self._tx() as db:
            db.execute("DELETE FROM events WHERE created_at < ?", (border,))
            db.execute("DELETE FROM mcp_calls WHERE created_at < ?", (border,))
            db.execute(
                "DELETE FROM provider_notifications WHERE received_at < ?",
                (_ts(_now() - NOTIFICATION_RETENTION),),
            )

    @staticmethod
    def _event(
        db: sqlite3.Connection, kind: str, text: str, account_id: int | None = None
    ) -> None:
        db.execute(
            "INSERT INTO events(kind, text, account_id, created_at) VALUES (?,?,?,?)",
            (kind, text[:MAX_TEXT], account_id, _ts(_now())),
        )

    @staticmethod
    def _balance(db: sqlite3.Connection, account_id: int) -> int:
        return db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM entries WHERE account_id = ?",
            (account_id,),
        ).fetchone()[0]

    @staticmethod
    def _insert_entry(
        db: sqlite3.Connection, account_id: int, kind: str, amount: int, **extra
    ) -> int:
        columns = ["account_id", "kind", "amount", "created_at", *extra]
        values = [account_id, kind, amount, _ts(_now()), *extra.values()]
        marks = ",".join("?" * len(columns))
        cur = db.execute(
            f"INSERT INTO entries({','.join(columns)}) VALUES ({marks})", values
        )
        return cur.lastrowid

    @staticmethod
    def _refund_debts(
        db: sqlite3.Connection, account_id: int, after_entry: int | None = None
    ) -> list[tuple[str, int]]:
        """Непогашенный долг по возвратам счёта, старые первыми."""
        sql = (
            "SELECT r.refund_id, r.debt + COALESCE((SELECT SUM(e.amount) FROM entries e "
            "WHERE e.kind='debt_repayment' AND e.refund_id = r.refund_id), 0) AS remaining "
            "FROM refunds r WHERE r.account_id = ?"
        )
        params: list = [account_id]
        if after_entry is not None:
            sql += " AND r.applied_after_entry >= ?"
            params.append(after_entry)
        sql += " ORDER BY r.id"
        return [
            (r["refund_id"], r["remaining"])
            for r in db.execute(sql, params).fetchall()
            if r["remaining"] > 0
        ]

    def _repay_debt(
        self,
        db: sqlite3.Connection,
        account_id: int,
        limit: int,
        after_entry: int | None = None,
    ) -> int:
        left = limit
        repaid = 0
        for refund_id, remaining in self._refund_debts(db, account_id, after_entry):
            if left <= 0:
                break
            part = min(left, remaining)
            self._insert_entry(
                db, account_id, "debt_repayment", -part, refund_id=refund_id
            )
            left -= part
            repaid += part
        if repaid:
            self._event(
                db,
                "debt_repaid",
                f"погашен долг по возвратам: {repaid} коп.",
                account_id,
            )
        return repaid

    # --- счета -------------------------------------------------------------

    def create_account(self, key_hash: str) -> int:
        if not isinstance(key_hash, str) or not key_hash:
            raise ValueError("key_hash должен быть непустой строкой")
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO accounts(key_hash, created_at) VALUES (?,?)",
                (key_hash, _ts(_now())),
            )
            return cur.lastrowid

    def account_by_key_hash(self, key_hash: str) -> int | None:
        rows = self._q(
            "SELECT id FROM accounts WHERE key_hash = ? AND revoked = 0", (key_hash,)
        )
        return rows[0]["id"] if rows else None

    def revoke_account(self, account_id: int) -> bool:
        with self._tx() as db:
            cur = db.execute(
                "UPDATE accounts SET revoked = 1 WHERE id = ?", (account_id,)
            )
            if cur.rowcount:
                self._event(db, "account_revoked", "счёт отозван", account_id)
            return cur.rowcount > 0

    def account_revoked(self, account_id: int) -> bool:
        rows = self._q("SELECT revoked FROM accounts WHERE id = ?", (account_id,))
        return bool(rows and rows[0]["revoked"])

    def balance(self, account_id: int) -> int:
        with self._lock:
            return self._balance(self._db, account_id)

    def has_credit(self, account_id: int) -> bool:
        rows = self._q(
            "SELECT 1 FROM payments WHERE account_id = ? AND credited = 1 LIMIT 1",
            (account_id,),
        )
        return bool(rows)

    def accounts(self) -> list[dict]:
        with self._lock:
            result = []
            for row in self._db.execute(
                "SELECT id FROM accounts ORDER BY id"
            ).fetchall():
                debt = sum(rem for _, rem in self._refund_debts(self._db, row["id"]))
                result.append(
                    {
                        "id": row["id"],
                        "balance": self._balance(self._db, row["id"]),
                        "debt": debt,
                    }
                )
            return result

    # --- списания ----------------------------------------------------------

    def charge(self, account_id: int, amount: int, tool: str) -> int:
        _check_amount(amount)
        with self._tx() as db:
            if self._balance(db, account_id) < amount:
                raise InsufficientFunds
            entry_id = self._insert_entry(db, account_id, "charge", -amount, tool=tool)
            db.execute("INSERT INTO open_charges(entry_id) VALUES (?)", (entry_id,))
            return entry_id

    def close_charge(self, entry_id: int) -> bool:
        with self._tx() as db:
            return (
                db.execute(
                    "DELETE FROM open_charges WHERE entry_id = ?", (entry_id,)
                ).rowcount
                > 0
            )

    def _reverse(self, db: sqlite3.Connection, entry_id: int) -> bool:
        if (
            db.execute(
                "DELETE FROM open_charges WHERE entry_id = ?", (entry_id,)
            ).rowcount
            == 0
        ):
            return False
        row = db.execute(
            "SELECT account_id, amount FROM entries WHERE id = ?", (entry_id,)
        ).fetchone()
        amount = -row["amount"]
        self._insert_entry(
            db, row["account_id"], "reversal", amount, charge_ref=entry_id
        )
        self._repay_debt(db, row["account_id"], amount, after_entry=entry_id)
        return True

    def reverse(self, entry_id: int) -> None:
        with self._tx() as db:
            self._reverse(db, entry_id)

    # --- квитанции ---------------------------------------------------------

    @staticmethod
    def _receipt_head(db: sqlite3.Connection) -> tuple[int, str] | None:
        """Хэш считается от тела последней квитанции, а не берётся из колонки
        hash: колонку можно поправить в обход шлюза, и тогда наружу на заверение
        и в поле prev следующей квитанции ушёл бы хэш, которого нет в журнале."""
        row = db.execute(
            "SELECT seq, receipt FROM receipts ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return row["seq"], body_hash(json.loads(row["receipt"])["body"])

    def add_receipt(self, entry_id: int, build: Callable[[int, str], dict]) -> dict:
        """Квитанция списания; повторный вызов возвращает уже выданную.

        build(seq, prev) подписывает и потому вызывается вне транзакции и вне
        замка журнала: подпись ГОСТ занимает десятки миллисекунд, и всё это время
        ни одно списание, зачисление или отмена не могли бы записаться. Расплата —
        за время подписи голова цепочки может уйти вперёд (другой поток, другое
        соединение, другой процесс). Поэтому вставка в короткой транзакции сама
        сверяет, что голова та же, по которой собрана квитанция; если нет —
        квитанция собирается заново. Без этой сверки две квитанции получили бы
        один номер или сослались бы на одну предыдущую, и журнал разошёлся бы
        навсегда: записи только дописываются. Цикл конечен: каждый проигранный
        круг означает, что чья-то квитанция записана.
        """
        while True:
            with self._lock:
                issued = self.receipt(entry_id)
                head = self._receipt_head(self._db)
            if issued is not None:
                return issued
            seq, prev = (head[0] + 1, head[1]) if head else (1, "")
            receipt = build(seq, prev)
            body = receipt["body"]
            if body.get("seq") != seq or body.get("prev") != prev:
                # ошибка сборщика, а не гонка: повтор дал бы то же самое
                raise ValueError("квитанция собрана не для своего места в цепочке")
            with self._tx() as db:
                row = db.execute(
                    "SELECT receipt FROM receipts WHERE entry_id = ?", (entry_id,)
                ).fetchone()
                if row:
                    return json.loads(row["receipt"])
                if self._receipt_head(db) != head:
                    continue
                db.execute(
                    "INSERT INTO receipts(seq, entry_id, hash, receipt, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (
                        seq,
                        entry_id,
                        body_hash(body),
                        json.dumps(receipt, ensure_ascii=False),
                        _ts(_now()),
                    ),
                )
                return receipt

    def receipt(self, entry_id: int) -> dict | None:
        rows = self._q("SELECT receipt FROM receipts WHERE entry_id = ?", (entry_id,))
        return json.loads(rows[0]["receipt"]) if rows else None

    def receipts(self) -> list[dict]:
        rows = self._q("SELECT receipt FROM receipts ORDER BY seq")
        return [json.loads(r["receipt"]) for r in rows]

    def recent_receipts(self, limit: int) -> list[dict]:
        """Последние квитанции, новые первыми."""
        rows = self._q(
            "SELECT receipt FROM receipts ORDER BY seq DESC LIMIT ?", (limit,)
        )
        return [json.loads(r["receipt"]) for r in rows]

    def receipt_by_seq(self, seq: int) -> dict | None:
        rows = self._q("SELECT receipt FROM receipts WHERE seq = ?", (seq,))
        return json.loads(rows[0]["receipt"]) if rows else None

    def receipt_head(self) -> tuple[int, str] | None:
        """Номер и хэш последней квитанции: то, что заверяется снаружи."""
        with self._lock:
            return self._receipt_head(self._db)

    # --- заверение журнала -------------------------------------------------

    def add_anchor(self, seq: int, digest: str, calendar: str, proof: bytes) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO anchors(seq, hash, calendar, proof, created_at) "
                "VALUES (?,?,?,?,?)",
                (seq, digest, calendar[:200], bytes(proof), _ts(_now())),
            )

    def last_anchor(self) -> dict | None:
        rows = self._q("SELECT * FROM anchors ORDER BY seq DESC LIMIT 1")
        if not rows:
            return None
        row = rows[0]
        return {
            "seq": row["seq"],
            "hash": row["hash"],
            "calendar": row["calendar"],
            "proof": bytes(row["proof"]),
            "created_at": _dt(row["created_at"]),
        }

    def add_anchor_upgrade(self, seq: int, height: int, proof: bytes) -> None:
        """Полное доказательство после записи в блок. Отдельной строкой: записи
        заверений не меняются, и исходный ответ календаря остаётся как был."""
        with self._tx() as db:
            db.execute(
                "INSERT INTO anchor_upgrades(seq, height, proof, created_at) "
                "VALUES (?,?,?,?)",
                (seq, height, bytes(proof), _ts(_now())),
            )

    def anchors(self) -> list[dict]:
        """Все заверения по порядку номеров: с ними сверяется журнал квитанций.
        block и full_proof — None, пока календарь не сообщил блок."""
        rows = self._q(
            "SELECT a.*, u.height AS block, u.proof AS full_proof FROM anchors a "
            "LEFT JOIN anchor_upgrades u ON u.seq = a.seq ORDER BY a.seq"
        )
        return [
            {
                "seq": row["seq"],
                "hash": row["hash"],
                "calendar": row["calendar"],
                "proof": bytes(row["proof"]),
                "created_at": _dt(row["created_at"]),
                "block": row["block"],
                "full_proof": None
                if row["full_proof"] is None
                else bytes(row["full_proof"]),
            }
            for row in rows
        ]

    def settled_charges(self) -> dict[int, int]:
        """Закрытые списания: номер записи → сумма в копейках.

        Закрытое — деньги взяты окончательно: записи нет среди открытых и у неё
        нет отмены. Только на такие списания выдаются квитанции.
        """
        rows = self._q(
            "SELECT e.id, -e.amount AS amount FROM entries e "
            "WHERE e.kind = 'charge' "
            "AND NOT EXISTS (SELECT 1 FROM open_charges o WHERE o.entry_id = e.id) "
            "AND NOT EXISTS (SELECT 1 FROM entries r "
            "WHERE r.kind = 'reversal' AND r.charge_ref = e.id)"
        )
        return {row["id"]: row["amount"] for row in rows}

    def note_receipt_gaps(self) -> list[int]:
        """Закрытые списания без квитанции, о которых ещё не сообщалось.

        Так выходит, когда процесс остановился между закрытием списания и
        подписью: деньги взяты, записи о сбое нет, и без этой сверки продавец
        узнал бы о дыре только из check-receipts. Задним числом квитанция не
        выдаётся: она заверяла бы результат, который покупатель мог не получить.
        Списания до первой квитанции не считаются — квитанции включили позже.
        Вызывается на старте, пока этот процесс сам ничего не подписывает; если
        журнал ведут два процесса, второй может застать чужую подпись на полпути
        и сообщить о списании, квитанция которого появится через мгновение.
        """
        charges = self.settled_charges()
        with self._tx() as db:
            first = db.execute("SELECT MIN(entry_id) AS e FROM receipts").fetchone()[
                "e"
            ]
            if first is None:
                return []
            have = {r["entry_id"] for r in db.execute("SELECT entry_id FROM receipts")}
            fresh = []
            for entry in sorted(charges):
                if entry <= first or entry in have:
                    continue
                if db.execute(
                    "INSERT OR IGNORE INTO notes(kind, key) VALUES (?,?)",
                    ("receipt_gap", str(entry)),
                ).rowcount:
                    # в той же транзакции, что и метка: иначе остановка между
                    # ними оставила бы метку без события, и о дыре не узнал бы никто
                    self._event(
                        db,
                        "receipt_missing",
                        f"Списание № {entry} закрыто, квитанции на него нет: шлюз "
                        "остановился до подписи или подпись не удалась. Задним "
                        "числом квитанция не выдаётся.",
                        None,
                    )
                    fresh.append(entry)
        return fresh

    def recover_open_charges(self) -> int:
        with self._tx() as db:
            ids = [
                r["entry_id"]
                for r in db.execute(
                    "SELECT entry_id FROM open_charges ORDER BY entry_id"
                )
            ]
            for entry_id in ids:
                self._reverse(db, entry_id)
            if ids:
                self._event(
                    db,
                    "charges_recovered",
                    f"отменено открытых списаний после перезапуска: {len(ids)}",
                )
            return len(ids)

    def charged_since(self, account_id: int, since: datetime) -> bool:
        rows = self._q(
            "SELECT 1 FROM entries c WHERE c.account_id = ? AND c.kind = 'charge' AND c.created_at > ? "
            "AND NOT EXISTS (SELECT 1 FROM entries r WHERE r.kind = 'reversal' AND r.charge_ref = c.id) LIMIT 1",
            (account_id, _ts(since)),
        )
        return bool(rows)

    def revenue(self, since: datetime) -> int:
        rows = self._q(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM entries "
            "WHERE kind IN ('charge','reversal') AND created_at >= ?",
            (_ts(since),),
        )
        return -rows[0]["s"]

    # --- платежи -----------------------------------------------------------

    def reserve_payment(
        self, account_id: int, amount: int, kind: str = "payment"
    ) -> int:
        _check_amount(amount)
        if kind not in ("payment", "invoice"):
            raise ValueError("kind должен быть payment или invoice")
        with self._tx() as db:
            if (
                db.execute(
                    "SELECT 1 FROM accounts WHERE id = ?", (account_id,)
                ).fetchone()
                is None
            ):
                raise ValueError("нет такого счёта")
            try:
                cur = db.execute(
                    "INSERT INTO payments(account_id, amount, status, kind, created_at) VALUES (?,?,?,?,?)",
                    (account_id, amount, "creating", kind, _ts(_now())),
                )
            except sqlite3.IntegrityError as exc:
                if "UNIQUE" in str(exc):
                    raise PaymentInProgress from None
                raise
            return cur.lastrowid

    def attach_payment(self, row_id: int, payment_id: str, url: str) -> bool:
        with self._tx() as db:
            row = db.execute(
                "SELECT status, payment_id FROM payments WHERE row_id = ?", (row_id,)
            ).fetchone()
            if row is None or row["payment_id"] is not None:
                return False
            new_status = "pending" if row["status"] == "creating" else row["status"]
            try:
                db.execute(
                    "UPDATE payments SET payment_id = ?, url = ?, status = ? WHERE row_id = ?",
                    (payment_id, url, new_status, row_id),
                )
            except sqlite3.IntegrityError:
                return False
            return row["status"] == "creating"

    def fail_payment(self, row_id: int) -> bool:
        with self._tx() as db:
            return (
                db.execute(
                    "UPDATE payments SET status = 'failed' WHERE row_id = ? "
                    "AND status IN ('creating','pending') AND credited = 0",
                    (row_id,),
                ).rowcount
                > 0
            )

    def payment_by_row(self, row_id: int) -> Payment | None:
        rows = self._q("SELECT * FROM payments WHERE row_id = ?", (row_id,))
        return _payment(rows[0]) if rows else None

    def link_invoice_payment(self, row_id: int, payment_id: str) -> bool:
        with self._tx() as db:
            try:
                return (
                    db.execute(
                        "UPDATE payments SET paid_payment_id = ? WHERE row_id = ? "
                        "AND kind = 'invoice' AND paid_payment_id IS NULL",
                        (payment_id, row_id),
                    ).rowcount
                    > 0
                )
            except sqlite3.IntegrityError:
                return False

    def flag_stale_creating(
        self, older_than: datetime, account_id: int | None = None
    ) -> int:
        sql = "SELECT row_id, account_id FROM payments WHERE status = 'creating' AND created_at < ?"
        params: list = [_ts(older_than)]
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        with self._tx() as db:
            count = 0
            for row in db.execute(sql, params).fetchall():
                first = db.execute(
                    "INSERT OR IGNORE INTO notes(kind,key) VALUES ('stale_creating_notice',?)",
                    (str(row["row_id"]),),
                ).rowcount
                if first:
                    message = f"Возможен неучтённый платёж. Строка {row['row_id']}: исход создания неизвестен. Проверьте кабинет ЮKassa перед rubl402 release-payment --intent-id {row['row_id']}."
                    self._event(db, "stale_creating", message, row["account_id"])
                    db.execute(
                        "INSERT INTO notices(text,created_at) VALUES (?,?)",
                        (message, _ts(_now())),
                    )
                    count += 1
            return count

    def release_payment(
        self, row_id: int, *, intent: bool, older_than: datetime, reason: str
    ) -> bool:
        """Решение владельца и история сохраняются вместе. Деньги не перемещаются."""
        condition = (
            "status='creating' AND payment_id IS NULL AND created_at < ?"
            if intent
            else "status='pending'"
        )
        params = (row_id, _ts(older_than)) if intent else (row_id,)
        with self._tx() as db:
            changed = db.execute(
                "UPDATE payments SET status='failed' WHERE row_id=? AND credited=0 AND "
                + condition,
                params,
            ).rowcount
            if changed:
                self._event(
                    db,
                    "payment_released",
                    f"Владелец освободил строку {row_id}. Причина: {reason[:300]}",
                    None,
                )
            return bool(changed)

    def payment(self, payment_id: str) -> Payment | None:
        rows = self._q(
            "SELECT * FROM payments WHERE payment_id = ? OR paid_payment_id = ? LIMIT 1",
            (payment_id, payment_id),
        )
        return _payment(rows[0]) if rows else None

    def open_payment(self, account_id: int) -> Payment | None:
        rows = self._q(
            "SELECT * FROM payments WHERE account_id = ? AND status IN ('creating','pending')",
            (account_id,),
        )
        return _payment(rows[0]) if rows else None

    def pending_payment(self, account_id: int) -> Payment | None:
        rows = self._q(
            "SELECT * FROM payments WHERE account_id = ? AND status = 'pending'",
            (account_id,),
        )
        return _payment(rows[0]) if rows else None

    def payments_to_check(self, limit: int, now: datetime) -> list[Payment]:
        rows = self._q(
            "SELECT * FROM payments WHERE credited = 0 AND payment_id IS NOT NULL "
            "AND status IN ('pending','failed') "
            "AND ((created_at >= ? AND check_failures < 20) OR last_checked IS NULL OR last_checked <= ?) "
            "ORDER BY last_checked IS NOT NULL, last_checked, row_id LIMIT ?",
            (_ts(now - timedelta(days=7)), _ts(now - timedelta(days=1)), limit),
        )
        return [_payment(r) for r in rows]

    def touch_payment_check(self, row_id: int, ok: bool) -> int:
        with self._tx() as db:
            db.execute(
                "UPDATE payments SET last_checked = ?, "
                "check_failures = CASE WHEN ? THEN 0 ELSE check_failures + 1 END WHERE row_id = ?",
                (_ts(_now()), 1 if ok else 0, row_id),
            )
            row = db.execute(
                "SELECT check_failures FROM payments WHERE row_id = ?", (row_id,)
            ).fetchone()
            return row["check_failures"] if row else 0

    def last_credited_payment(self, account_id: int) -> Payment | None:
        rows = self._q(
            "SELECT * FROM payments WHERE account_id = ? AND credited = 1 "
            "ORDER BY credited_at DESC, row_id DESC LIMIT 1",
            (account_id,),
        )
        return _payment(rows[0]) if rows else None

    def mark_payment(self, payment_id: str, status: str) -> bool:
        if status != "canceled":
            raise ValueError("шлюз закрывает платёж только статусом canceled")
        with self._tx() as db:
            return (
                db.execute(
                    "UPDATE payments SET status = 'canceled' WHERE (payment_id = ? OR paid_payment_id = ?) "
                    "AND credited = 0 AND status IN ('pending','failed')",
                    (payment_id, payment_id),
                ).rowcount
                > 0
            )

    def reduce_payment_amount(self, row_id: int, amount: int) -> bool:
        """Уменьшает запрошенную сумму до фактически оплаченной, только вниз.

        Нужно, когда ЮKassa подтвердила меньше запрошенного: credit_payment требует
        точного совпадения, а предел возврата считается от зачисленного. Вверх,
        на зачисленной и на закрытой (canceled) строке не действует: False.
        Повтор безопасен: сумма уже равна — False, ничего не меняется.
        """
        _check_amount(amount)
        with self._tx() as db:
            return (
                db.execute(
                    "UPDATE payments SET amount = ? WHERE row_id = ? AND amount > ? "
                    "AND credited = 0 AND status IN ('pending','failed')",
                    (amount, row_id, amount),
                ).rowcount
                > 0
            )

    def credit_payment(self, payment_id: str, amount: int) -> bool:
        _check_amount(amount)
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM payments WHERE payment_id = ? OR paid_payment_id = ? LIMIT 1",
                (payment_id, payment_id),
            ).fetchone()
            if (
                row is None
                or row["credited"]
                or row["status"] in ("canceled", "creating")
            ):
                return False
            if row["amount"] != amount:
                raise ValueError("сумма зачисления не совпадает с запрошенной")
            db.execute(
                "UPDATE payments SET status = 'succeeded', credited = 1, credited_at = ? WHERE row_id = ?",
                (_ts(_now()), row["row_id"]),
            )
            self._insert_entry(
                db, row["account_id"], "topup", amount, payment_row=row["row_id"]
            )
            self._repay_debt(db, row["account_id"], amount)
            return True

    def gateway_tag(self) -> str:
        with self._tx() as db:
            row = db.execute(
                "SELECT value FROM meta WHERE key = 'gateway_tag'"
            ).fetchone()
            if row:
                return row["value"]
            tag = "".join(secrets.choice(_TAG_ALPHABET) for _ in range(8))
            db.execute("INSERT INTO meta(key, value) VALUES ('gateway_tag', ?)", (tag,))
            return tag

    def unlinked_invoices(self) -> list[Payment]:
        rows = self._q(
            "SELECT * FROM payments WHERE kind = 'invoice' AND payment_id IS NOT NULL "
            "AND paid_payment_id IS NULL AND status != 'canceled' ORDER BY row_id"
        )
        return [_payment(r) for r in rows]

    def topups_last_24h(self, account_id: int) -> int:
        rows = self._q(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM payments WHERE account_id = ? AND created_at >= ? "
            "AND (status IN ('creating','pending','succeeded') OR (status = 'failed' AND payment_id IS NOT NULL))",
            (account_id, _ts(_now() - timedelta(hours=24))),
        )
        return rows[0]["s"]

    # --- возвраты ----------------------------------------------------------

    def apply_refund(
        self, refund_id: str, payment_id: str, amount: int
    ) -> RefundOutcome:
        _check_amount(amount)
        with self._tx() as db:
            known = db.execute(
                "SELECT refund_id FROM refunds WHERE refund_id = ?", (refund_id,)
            ).fetchone()
            if known:
                rows = db.execute(
                    "SELECT debt + COALESCE((SELECT SUM(amount) FROM entries WHERE kind='debt_repayment' "
                    "AND refund_id = refunds.refund_id), 0) AS d FROM refunds WHERE refund_id = ?",
                    (refund_id,),
                ).fetchone()
                return RefundOutcome("duplicate", rows["d"], "")
            pay = db.execute(
                "SELECT * FROM payments WHERE payment_id = ? OR paid_payment_id = ? LIMIT 1",
                (payment_id, payment_id),
            ).fetchone()
            if pay is None or not pay["credited"]:
                return RefundOutcome("rejected", 0, "not_credited")
            refunded = db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE payment_row = ?",
                (pay["row_id"],),
            ).fetchone()[0]
            if refunded + amount > pay["amount"]:
                return RefundOutcome("rejected", 0, "over_credited")
            account_id = pay["account_id"]
            taken = min(max(self._balance(db, account_id), 0), amount)
            debt = amount - taken
            last_entry = db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM entries"
            ).fetchone()[0]
            db.execute(
                "INSERT INTO refunds(refund_id, payment_row, account_id, amount, debt, applied_after_entry, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    refund_id,
                    pay["row_id"],
                    account_id,
                    amount,
                    debt,
                    last_entry,
                    _ts(_now()),
                ),
            )
            if taken > 0:
                self._insert_entry(
                    db, account_id, "refund", -taken, refund_id=refund_id
                )
            if debt:
                self._event(
                    db,
                    "refund_debt",
                    f"возврат больше остатка, долг {debt} коп.",
                    account_id,
                )
            return RefundOutcome("applied", debt, "")

    def refund_known(self, refund_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM refunds WHERE refund_id = ?", (refund_id,)))

    # --- компенсации и согласования ----------------------------------------

    def compensate_within_limits(
        self,
        account_id: int,
        amount: int,
        reason: str,
        *,
        since: datetime,
        per_account: int,
        total: int,
    ) -> bool:
        _check_amount(amount)
        with self._tx() as db:
            base = (
                "SELECT COALESCE(SUM(amount), 0) FROM entries WHERE kind = 'compensation' "
                "AND approval_id IS NULL AND created_at >= ?"
            )
            all_sum = db.execute(base, (_ts(since),)).fetchone()[0]
            own_sum = db.execute(
                base + " AND account_id = ?", (_ts(since), account_id)
            ).fetchone()[0]
            if own_sum + amount > per_account or all_sum + amount > total:
                return False
            self._insert_entry(db, account_id, "compensation", amount, reason=reason)
            return True

    def create_approval(
        self, kind: str, payload: dict, *, notice: str | None = None
    ) -> int:
        if kind != "compensation":
            raise ValueError("неизвестный вид согласования")
        account_id, amount, reason = (
            payload.get("account_id"),
            payload.get("amount"),
            payload.get("reason"),
        )
        if type(account_id) is not int or not isinstance(reason, str):
            raise ValueError("в payload нужны account_id (int) и reason (str)")
        _check_amount(amount)
        if notice is not None and (
            not isinstance(notice, str) or not 0 < len(notice) <= MAX_TEXT
        ):
            raise ValueError("некорректный текст согласования")
        nonce = "".join(secrets.choice(_TAG_ALPHABET) for _ in range(8))
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO approvals(kind, payload, nonce, created_at) VALUES (?,?,?,?)",
                (kind, json.dumps(payload, ensure_ascii=False), nonce, _ts(_now())),
            )
            approval_id = cur.lastrowid
            if notice is not None:
                db.execute(
                    "INSERT INTO notices(text, approval_id, created_at) VALUES (?,?,?)",
                    (notice, approval_id, _ts(_now())),
                )
            return approval_id

    def approval(self, approval_id: int) -> dict | None:
        rows = self._q("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        if not rows:
            return None
        r = rows[0]
        return {
            "kind": r["kind"],
            "payload": json.loads(r["payload"]),
            "status": r["status"],
            "nonce": r["nonce"],
        }

    def apply_approval(self, approval_id: int, approved: bool) -> ApprovalOutcome:
        if type(approved) is not bool:
            raise ValueError("approved должен быть bool")
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                return ApprovalOutcome(False, False, None)
            payload = json.loads(row["payload"])
            if row["status"] != "pending":
                return ApprovalOutcome(False, row["status"] == "approved", payload)
            revoked = db.execute(
                "SELECT revoked FROM accounts WHERE id = ?", (payload["account_id"],)
            ).fetchone()
            if approved and (revoked is None or revoked["revoked"]):
                db.execute(
                    "UPDATE approvals SET status = 'rejected', decided_at = ? WHERE id = ?",
                    (_ts(_now()), approval_id),
                )
                return ApprovalOutcome(True, False, payload, "revoked")
            db.execute(
                "UPDATE approvals SET status = ?, decided_at = ? WHERE id = ?",
                ("approved" if approved else "rejected", _ts(_now()), approval_id),
            )
            if approved:
                self._insert_entry(
                    db,
                    payload["account_id"],
                    "compensation",
                    payload["amount"],
                    reason=payload["reason"],
                    approval_id=approval_id,
                )
            return ApprovalOutcome(True, approved, payload)

    # --- сверка ------------------------------------------------------------

    def note_once(self, kind: str, key: str) -> bool:
        with self._tx() as db:
            return (
                db.execute(
                    "INSERT OR IGNORE INTO notes(kind, key) VALUES (?,?)", (kind, key)
                ).rowcount
                > 0
            )

    def saw_test_payment(self) -> bool:
        """Зачислялся ли хоть один платёж тестового магазина: с этого момента
        деньги на счетах нельзя называть настоящими."""
        return bool(
            self._q("SELECT 1 FROM notes WHERE kind = 'test_payment' AND key = 'seen'")
        )

    def defer(self, kind: str, key: str, data: str = "") -> bool:
        with self._tx() as db:
            return (
                db.execute(
                    "INSERT OR IGNORE INTO deferred(kind, key, data, first_seen) VALUES (?,?,?,?)",
                    (kind, key, data, _ts(_now())),
                ).rowcount
                > 0
            )

    def list_refund(self, refund_id: str, payment_id: str) -> None:
        """Запомнить и поставить новый возврат в очередь в одной транзакции."""
        with self._tx() as db:
            added = db.execute(
                "INSERT OR IGNORE INTO notes(kind, key) VALUES ('refund_listed', ?)",
                (refund_id,),
            ).rowcount
            if added:
                db.execute(
                    "INSERT OR IGNORE INTO deferred(kind,key,data,first_seen) "
                    "VALUES ('refund',?,?,?)",
                    (refund_id, payment_id, _ts(_now())),
                )

    def refunds_to_check(
        self, limit: int, now: datetime, max_failures: int
    ) -> list[dict]:
        return [
            dict(row)
            for row in self._q(
                "SELECT key, data, failures FROM deferred WHERE kind='refund' "
                "AND (failures < ? OR last_try IS NULL OR last_try <= ?) "
                "ORDER BY last_try IS NOT NULL,last_try,first_seen LIMIT ?",
                (max_failures, _ts(now - timedelta(days=1)), limit),
            )
        ]

    def deferred(self, kind: str, limit: int | None = None) -> list[dict]:
        sql = (
            "SELECT key, data, first_seen, last_try FROM deferred WHERE kind = ? "
            "ORDER BY last_try IS NOT NULL, last_try, first_seen"
        )
        params: list = [kind]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [
            {
                "key": r["key"],
                "data": r["data"],
                "first_seen": _dt(r["first_seen"]),
                "last_try": _dt(r["last_try"]),
            }
            for r in self._q(sql, tuple(params))
        ]

    def touch_deferred(self, kind: str, key: str, ok: bool = True) -> int:
        with self._tx() as db:
            db.execute(
                "UPDATE deferred SET last_try = ?, failures = CASE WHEN ? THEN 0 ELSE failures + 1 END "
                "WHERE kind = ? AND key = ?",
                (_ts(_now()), 1 if ok else 0, kind, key),
            )
            row = db.execute(
                "SELECT failures FROM deferred WHERE kind = ? AND key = ?", (kind, key)
            ).fetchone()
            return row["failures"] if row else 0

    def resolve_deferred(self, kind: str, key: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM deferred WHERE kind = ? AND key = ?", (kind, key))

    def oldest_payment_at(self) -> datetime | None:
        return _dt(self._q("SELECT MIN(created_at) AS m FROM payments")[0]["m"])

    def get_mark(self, name: str) -> datetime | None:
        rows = self._q("SELECT at FROM marks WHERE name = ?", (name,))
        return _dt(rows[0]["at"]) if rows else None

    def set_mark(self, name: str, at: datetime) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO marks(name, at) VALUES (?,?)", (name, _ts(at))
            )

    def clear_mark(self, name: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM marks WHERE name = ?", (name,))

    # --- очередь уведомлений -----------------------------------------------

    def enqueue_notice(self, text: str, approval_id: int | None = None) -> int:
        if not isinstance(text, str) or not text:
            raise ValueError("текст уведомления должен быть непустой строкой")
        if len(text) > MAX_TEXT:
            raise ValueError("текст уведомления длиннее MAX_TEXT")
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO notices(text, approval_id, created_at) VALUES (?,?,?)",
                (text, approval_id, _ts(_now())),
            )
            return cur.lastrowid

    def unsent_notices(
        self, limit: int = 50, *, retry_threshold: int | None = None
    ) -> list[dict]:
        if retry_threshold is None:
            rows = self._q(
                "SELECT * FROM notices WHERE state=0 ORDER BY id LIMIT ?", (limit,)
            )
        else:
            # Сохраняем место для непроверенного хвоста за многочисленными браками.
            rows = self._q(
                "SELECT * FROM notices WHERE state=0 AND (failures < ? OR id IN "
                "(SELECT id FROM notices WHERE state=0 AND failures >= ? ORDER BY failures,id LIMIT ?)) "
                "ORDER BY id LIMIT ?",
                (retry_threshold, retry_threshold, min(5, max(0, limit - 1)), limit),
            )
        return [
            {
                "id": r["id"],
                "text": r["text"],
                "approval_id": r["approval_id"],
                "failures": r["failures"],
            }
            for r in rows
        ]

    def mark_notice_sent(self, notice_id: int) -> None:
        with self._tx() as db:
            db.execute("UPDATE notices SET state = 1 WHERE id = ?", (notice_id,))

    def mirror_unsent_notices(self) -> None:
        """Один раз сохраняет локальную копию недоставленных уведомлений."""
        with self._tx() as db:
            rows = db.execute(
                "SELECT n.id,n.text,n.approval_id FROM notices n "
                "LEFT JOIN approvals a ON a.id=n.approval_id "
                "WHERE n.state=0 AND (n.approval_id IS NULL OR a.status='pending') "
                "AND NOT EXISTS (SELECT 1 FROM notes WHERE kind='notice_mirrored' "
                "AND key=CAST(n.id AS TEXT)) ORDER BY n.id"
            ).fetchall()
            for row in rows:
                aid = row["approval_id"]
                text = (
                    row["text"]
                    if aid is None
                    else f"Согласование {aid}. rubl402 approve {aid} / rubl402 reject {aid}. {row['text']}"
                )
                self._event(
                    db,
                    "owner_notice" if aid is None else "owner_approval_request",
                    text,
                    None,
                )
                db.execute(
                    "INSERT INTO notes(kind,key) VALUES ('notice_mirrored',?)",
                    (str(row["id"]),),
                )

    def fail_notice(self, notice_id: int) -> int:
        with self._tx() as db:
            db.execute(
                "UPDATE notices SET failures = failures + 1 WHERE id = ?", (notice_id,)
            )
            row = db.execute(
                "SELECT failures FROM notices WHERE id = ?", (notice_id,)
            ).fetchone()
            return row["failures"] if row else 0

    def drop_notice(self, notice_id: int) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE notices SET state = 2 WHERE id = ? AND state = 0", (notice_id,)
            )

    # --- события и журнал вызовов ------------------------------------------

    def add_event(self, kind: str, text: str, account_id: int | None = None) -> None:
        with self._tx() as db:
            self._event(db, kind, text, account_id)

    def events(self, limit: int = 50) -> list[dict]:
        rows = self._q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "text": r["text"],
                "account_id": r["account_id"],
                "created_at": _dt(r["created_at"]),
            }
            for r in rows
        ]

    def last_event_at(self, kind: str) -> datetime | None:
        rows = self._q(
            "SELECT MAX(created_at) AS m FROM events WHERE kind = ?", (kind,)
        )
        return _dt(rows[0]["m"])

    def save_notification(
        self, provider: str, source: str, sign: str, body: bytes
    ) -> int:
        """Сырое тело уведомления: пишется до разбора и больше не меняется."""
        with self._tx() as db:
            cur = db.execute(
                "INSERT INTO provider_notifications(provider, source, sign, body, received_at) "
                "VALUES (?,?,?,?,?)",
                (provider, source[:64], sign[:200], bytes(body), _ts(_now())),
            )
            return cur.lastrowid

    def notifications(self, provider: str, limit: int = 50) -> list[dict]:
        rows = self._q(
            "SELECT id, source, sign, body, received_at FROM provider_notifications "
            "WHERE provider = ? ORDER BY id DESC LIMIT ?",
            (provider, limit),
        )
        return [dict(r) for r in rows]

    def log_mcp_call(
        self, actor: str, tool: str, args: dict, ok: bool, summary: str
    ) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO mcp_calls(actor, tool, args, ok, summary, created_at) VALUES (?,?,?,?,?,?)",
                (
                    actor,
                    tool,
                    json.dumps(args, ensure_ascii=False, default=str),
                    1 if ok else 0,
                    summary[:MAX_TEXT],
                    _ts(_now()),
                ),
            )

    def mcp_calls(self, limit: int = 50) -> list[dict]:
        rows = self._q("SELECT * FROM mcp_calls ORDER BY id DESC LIMIT ?", (limit,))
        return [
            {
                "id": r["id"],
                "actor": r["actor"],
                "tool": r["tool"],
                "args": json.loads(r["args"]),
                "ok": bool(r["ok"]),
                "summary": r["summary"],
                "created_at": _dt(r["created_at"]),
            }
            for r in rows
        ]


def _split_script(script: str) -> list[str]:
    """Делит схему на операторы; триггеры содержат `;` внутри BEGIN ... END."""
    statements, current = [], []
    for line in script.splitlines():
        current.append(line)
        stripped = line.strip()
        if stripped.endswith(";") and (
            not any("CREATE TRIGGER" in c for c in current) or stripped.endswith("END;")
        ):
            statements.append("\n".join(current))
            current = []
    return [s for s in statements if s.strip()]


def split_notice(text: str) -> list[str]:
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > MAX_TEXT:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:MAX_TEXT])
            line = line[MAX_TEXT:]
        candidate = line if not current else current + "\n" + line
        if len(candidate) > MAX_TEXT:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current or not parts:
        parts.append(current)
    return parts


class EventThrottle:
    def __init__(
        self,
        ledger: Ledger,
        every_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ledger = ledger
        self._every = every_s
        self._clock = clock
        self._last: dict[tuple[str, int | None], float] = {}
        self._skipped: dict[tuple[str, int | None], int] = {}
        self._lock = threading.Lock()

    def event(self, kind: str, text: str, account_id: int | None = None) -> None:
        key = (kind, account_id)
        now = self._clock()
        with self._lock:
            last = self._last.get(key)
            if last is not None and now - last < self._every:
                self._skipped[key] = self._skipped.get(key, 0) + 1
                return
            skipped = self._skipped.pop(key, 0)
            self._last[key] = now
        suffix = f" (ещё {skipped} таких же подавлено)" if skipped else ""
        self._ledger.add_event(kind, text + suffix, account_id)
