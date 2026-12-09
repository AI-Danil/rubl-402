"""Команды: rubl402 serve, demo, saas, revoke, check-receipts, export-anchor,
verify-receipt."""

import argparse
import asyncio
import fcntl
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from rubl402.cashier import CREATING_TTL
from rubl402.config import check_receipt_secret, load_settings
from rubl402.ledger import Ledger
from rubl402.notify import TelegramError, TelegramNotifier

LOCAL_BINDS = ("127.0.0.1", "localhost", "::1")
EXIT_FAIL = 2
# verify-receipt: пределы на чужие данные — файл квитанции и ответ с ключами
RECEIPT_FILE_MAX_BYTES = 1024 * 1024
KEYS_MAX_BYTES = 65536
KEYS_DEADLINE_S = 15.0
_keys_transport = None  # подмена сети в тестах
_SIGNATURES = ("ed25519", "ml-dsa-65", "gost-34.10-2012-256")


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return EXIT_FAIL


def _lock(db_path: str):
    """Один процесс на одну базу: исключительная блокировка без ожидания.

    Держится до выхода процесса; файл закрывать нельзя, иначе замок снимется.
    """
    handle = open(f"{db_path}.lock", "w")  # noqa: SIM115
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _serve(args: argparse.Namespace) -> int:
    try:
        settings = load_settings()
    except ValueError as exc:
        return _fail(str(exc))
    db_dir = Path(settings.db_path).resolve().parent
    if not db_dir.is_dir():
        return _fail(f"нет папки для файла базы: {db_dir}")
    if not Path(settings.prices_path).is_file():
        return _fail(
            f"нет файла прайса {settings.prices_path}: запустите `rubl402 init`"
        )
    if args.host not in LOCAL_BINDS and not settings.public_host:
        return _fail("для нелокального --host задайте PUBLIC_HOST")
    lock = _lock(settings.db_path)
    if lock is None:
        return _fail("шлюз на этой базе уже запущен")
    import uvicorn

    from rubl402.app import build_app

    with lock:
        try:
            token = settings.telegram_token.strip()
            if token and not any(c.isspace() for c in token):
                asyncio.run(_probe_bot(settings))
            app = build_app(
                settings,
                probe_yookassa=True,
                bind_host=args.host,
                bind_port=args.port,
                # Боевой запуск: деньги настоящие. Исключение одно — Продамус в
                # демо-режиме, где оплата проходит без списания с карты; флаг
                # демо-режима при приёме через ЮKassa ничего не значит.
                livemode=not (
                    settings.payment_provider == "prodamus"
                    and settings.prodamus_demo_mode
                ),
            )
        except (ValueError, OSError, TelegramError) as exc:
            return _fail(f"не удалось собрать сервис: {exc}")
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def _demo(args: argparse.Namespace) -> int:
    """Демо-стенд. Переменные ЮKassa здесь не читаются: берётся только модель."""
    from rubl402.demo.stand import DemoStand, LlmConfig, parse_llm_cap

    try:
        settings = load_settings()
        cap = parse_llm_cap(os.environ.get("DEMO_LLM_DAILY_CAP"))
    except ValueError as exc:
        return _fail(str(exc))
    if args.host not in LOCAL_BINDS and not settings.public_host:
        return _fail("для нелокального --host задайте PUBLIC_HOST")
    llm = None
    if settings.llm_base_url and settings.llm_model:
        llm = LlmConfig(
            settings.llm_base_url,
            settings.llm_api_key,
            settings.llm_model,
            settings.llm_extra_headers,
            settings.llm_extra_body,
        )
    import uvicorn

    stand = DemoStand(
        llm=llm,
        llm_cap=cap,
        public_host=settings.public_host,
        bind_host=args.host,
        bind_port=args.port,
    )
    try:
        uvicorn.run(stand, host=args.host, port=args.port, log_level="warning")
    except RuntimeError as exc:
        return _fail(str(exc))
    return 0


def _saas(args: argparse.Namespace) -> int:
    """Режим сервиса: много продавцов в одном процессе, секрет обязателен."""
    from rubl402.saas.crypto import require_secret

    try:
        secret = require_secret(os.environ.get("SAAS_SECRET_KEY"))
        settings = load_settings()
    except ValueError as exc:
        return _fail(str(exc))
    if args.host not in LOCAL_BINDS and not settings.public_host:
        return _fail("для нелокального --host задайте PUBLIC_HOST")
    try:
        # секрет сервиса — он же секрет квитанций всех продавцов
        check_receipt_secret("SAAS_SECRET_KEY", secret)
    except ValueError as exc:
        return _fail(str(exc))
    data_dir = Path(args.data_dir).resolve()
    try:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return _fail(f"нет доступа к папке данных: {data_dir}")
    lock = _lock(str(data_dir / "control.db"))
    if lock is None:
        return _fail("сервис на этой папке данных уже запущен")
    import uvicorn

    from rubl402.saas.web import SaasApp

    with lock:
        app = SaasApp(
            data_dir,
            secret,
            public_host=settings.public_host,
            bind_host=args.host,
            bind_port=args.port,
            anchor_urls=settings.receipt_anchor_urls,
            anchor_interval=settings.receipt_anchor_interval_seconds,
        )
        try:
            uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        except RuntimeError as exc:
            return _fail(str(exc))
    return 0


async def _probe_bot(settings):
    ledger = Ledger(settings.db_path)
    try:
        bot = TelegramNotifier(
            settings.telegram_token, settings.telegram_chat_id, ledger
        )
        try:
            await bot.probe()
        except TelegramError as exc:
            if exc.code in (401, 404):
                raise
            print(
                "Telegram временно недоступен. Уведомления останутся в очереди.",
                file=sys.stderr,
            )
        finally:
            await bot.aclose()
    finally:
        ledger.close()


def _check_receipts(args: argparse.Namespace) -> int:
    """Проверка журнала квитанций: подписи, нумерация, связь каждой с предыдущей,
    сверка с заверениями и с журналом списаний."""
    from rubl402.anchor import check_proof
    from rubl402.receipts import ReceiptSigner, body_hash, check_chain

    try:
        path = args.db or load_settings().db_path
        secret = os.environ.get("RECEIPT_SECRET_KEY") or os.environ.get(
            "SAAS_SECRET_KEY"
        )
        # Здесь только длина: команда ничего не подписывает, и журнал, выданный
        # когда-то со слабым секретом, должен оставаться проверяемым.
        keys = ReceiptSigner(secret).public_keys()
    except ValueError as exc:
        return _fail(str(exc))
    if not Path(path).is_file():
        return _fail("База шлюза не найдена")
    ledger = Ledger(path)
    try:
        tag = ledger.gateway_tag()
        chain = ledger.receipts()
        anchors = ledger.anchors()
        charges = ledger.settled_charges()
    finally:
        ledger.close()
    broken = check_chain(chain, keys, tag)
    if broken is not None:
        return _fail(
            f"Журнал квитанций расходится на записи {broken} из {len(chain)}: "
            "подпись неверна, запись изменена, пропущена или выдана другим шлюзом."
        )
    # Цепочка цела, значит номера идут подряд с единицы. Но обрезанный с конца или
    # переписанный и переподписанный владельцем журнал тоже «цел» — это ловит
    # только сверка с хэшами, которые уже ушли в блокчейн.
    for anchor in anchors:
        seq = anchor["seq"]
        if not 1 <= seq <= len(chain):
            return _fail(
                f"Заверение есть, но квитанция № {seq} в журнале отсутствует: "
                f"журнал обрезан после заверения. Квитанций сейчас: {len(chain)}."
            )
        if body_hash(chain[seq - 1]["body"]) != anchor["hash"]:
            return _fail(
                f"Заверение есть, но квитанция № {seq} изменена после заверения: "
                "её хэш не равен заверенному. Журнал переписан."
            )
    seen: set[int] = set()
    for receipt in chain:
        body = receipt["body"]
        seq, entry, amount = body["seq"], body.get("entry"), body.get("amount_kopecks")
        # type is int: True равно 1, и квитанция «на списание № True» сошлась бы
        if type(entry) is not int or entry not in charges or entry in seen:
            return _fail(
                f"Квитанция № {seq} не сходится с журналом списаний: закрытого "
                "списания, на которое она выдана, нет, или на него выдано две."
            )
        if type(amount) is not int or amount != charges[entry]:
            return _fail(
                f"Квитанция № {seq} не сходится с журналом списаний: "
                f"в квитанции {_rubles(amount)}, списано {_rubles(charges[entry])}."
            )
        seen.add(entry)
    # Хэш выше сверялся и с негодной отметкой: он записан шлюзом в момент
    # заверения и остаётся уликой. Доказательством для третьего лица служит
    # только отметка, которую примет `ots verify`.
    good = confirmed = 0
    for anchor in anchors:
        try:
            check_proof(anchor["proof"])
        except (ValueError, RecursionError):
            print(
                f"Внимание: заверение № {anchor['seq']} от календаря "
                f"{_plain(anchor['calendar'])} не является отметкой "
                "OpenTimestamps, как доказательство не годится."
            )
            continue
        good += 1
        if anchor["full_proof"] is None:
            continue
        try:
            check_proof(anchor["full_proof"])
        except (ValueError, RecursionError):
            print(
                f"Внимание: полное доказательство заверения № {anchor['seq']} "
                "не разбирается как отметка; заверение считается ждущим."
            )
            continue
        confirmed += 1
    print(
        f"Квитанций: {len(chain)}. Подписи верны, журнал цел. "
        f"Заверений: {len(anchors)}, годных: {good}, расхождений с журналом нет. "
        f"Из годных календарь сообщил блок Bitcoin — подтверждено блоком: "
        f"{confirmed}, ждут подтверждения: {good - confirmed}. "
        "Блок здесь не проверяется: это делает ots verify."
    )
    try:
        check_receipt_secret("RECEIPT_SECRET_KEY", secret)
    except ValueError:
        print(
            "Внимание: секрет квитанций слабый (короче 32 знаков или из "
            "повторяющихся). Подписи сходятся, но тот, кто подберёт секрет, "
            "выпустит такие же. Шлюз с таким секретом не запустится."
        )
    missing = len(charges) - len(seen)
    if missing:
        print(
            f"Внимание: закрытых списаний без квитанции: {missing}. Так бывает, "
            "если квитанции включили позже или выдача не удалась (событие "
            "receipt_failed в Журнале). Деньги по ним списаны, подтверждения нет."
        )
    return 0


def _rubles(kopecks: object) -> str:
    """Копейки → «1500,50 ₽» целочисленно; не число — как есть, без догадок."""
    if type(kopecks) is not int or kopecks < 0:
        return _plain(kopecks)
    return f"{kopecks // 100},{kopecks % 100:02d} ₽"


def _plain(value: object) -> str:
    """Значение из чужого файла для печати: одна строка, без управляющих знаков."""
    if value is None:
        return "не указано"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return "".join(c if c.isprintable() else "?" for c in text)[:100]


def _export_anchor(args: argparse.Namespace) -> int:
    """Заверения журнала — парами файлов для клиента OpenTimestamps."""
    from rubl402.anchor import ots_file
    from rubl402.receipts import body_hash, canonical

    try:
        path = args.db or load_settings().db_path
    except ValueError as exc:
        return _fail(str(exc))
    if not Path(path).is_file():
        return _fail("База шлюза не найдена")
    ledger = Ledger(path)
    try:
        anchors = ledger.anchors()
        if args.seq is not None:
            chosen = [a for a in anchors if a["seq"] == args.seq]
        else:
            chosen = anchors if args.all else anchors[-1:]
        receipts = {a["seq"]: ledger.receipt_by_seq(a["seq"]) for a in chosen}
    finally:
        ledger.close()
    if not anchors:
        return _fail("Журнал ещё не заверялся")
    if not chosen:
        known = ", ".join(str(a["seq"]) for a in anchors[-20:])
        return _fail(
            f"Заверения по квитанции № {args.seq} нет. Заверены квитанции №: {known}"
        )
    # Сначала проверка всех, потом запись: пара, где хэш файла квитанции не равен
    # хэшу в .ots, проверку клиентом не пройдёт никогда, и выгружать её нельзя.
    for anchor in chosen:
        seq, receipt = anchor["seq"], receipts[anchor["seq"]]
        if receipt is None:
            return _fail(
                f"Заверение есть, но квитанция № {seq} в журнале отсутствует: "
                "журнал обрезан после заверения. Ничего не выгружено."
            )
        try:
            same = body_hash(receipt["body"]) == anchor["hash"]
        except (KeyError, TypeError, ValueError):
            same = False
        if not same:
            return _fail(
                f"Заверение есть, но квитанция № {seq} в журнале изменена: её хэш "
                "не равен заверенному. Ничего не выгружено."
            )
    out = Path(args.out)
    try:
        out.mkdir(parents=True, exist_ok=True)
        for anchor in chosen:
            body = out / f"receipt-{anchor['seq']}.json"
            body.write_bytes(canonical(receipts[anchor["seq"]]["body"]))
            proof = out / f"{body.name}.ots"
            full = anchor["full_proof"]
            proof.write_bytes(
                ots_file(bytes.fromhex(anchor["hash"]), full or anchor["proof"])
            )
            print(
                f"Квитанция № {anchor['seq']}, заверена "
                f"{anchor['created_at']:%Y-%m-%d %H:%M} UTC через "
                f"{anchor['calendar']}.\nПроверка: ots verify {proof}"
            )
            if full is not None:
                # шлюз блок не проверял: высота — со слов календаря
                print(
                    f"Календарь сообщил блок Bitcoin № {anchor['block']}; "
                    "ots verify сверит это с блокчейном."
                )
    except OSError:
        return _fail(f"нет доступа к папке: {out}")
    if any(a["full_proof"] is None for a in chosen):
        print(
            "Для заверений без номера блока блокчейн подтверждает запись через "
            "несколько часов; до этого сначала выполните: ots upgrade ФАЙЛ.ots"
        )
    return 0


def _load_json(raw: bytes) -> object:
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("это не JSON") from None


def _read_limited_file(path: str, limit: int) -> bytes:
    try:
        with open(path, "rb") as handle:
            raw = handle.read(limit + 1)
    except OSError:
        raise ValueError("файл не читается") from None
    if len(raw) > limit:
        raise ValueError("файл слишком большой")
    return raw


async def _fetch_keys(url: str) -> bytes:
    import httpx2

    from rubl402.anchor import fetch_limited

    try:
        async with httpx2.AsyncClient(
            transport=_keys_transport, timeout=KEYS_DEADLINE_S, follow_redirects=False
        ) as http:
            return await fetch_limited(
                http, "GET", url, limit=KEYS_MAX_BYTES, deadline=KEYS_DEADLINE_S
            )
    except (httpx2.HTTPError, httpx2.InvalidURL, TimeoutError):
        # перенаправление — тоже отказ: ключи берутся только с названного адреса
        raise ValueError(
            "адрес не ответил списком ключей (нужен ответ 200 без перенаправления, "
            f"не больше {KEYS_MAX_BYTES} байт, за {KEYS_DEADLINE_S:.0f} с)"
        ) from None


def _read_keys(source: str) -> object:
    from urllib.parse import urlsplit

    if "://" not in source:
        return _load_json(_read_limited_file(source, KEYS_MAX_BYTES))
    try:
        parts = urlsplit(source)
        ok = parts.scheme == "https" and parts.hostname and not parts.username
    except ValueError:
        ok = False
    if not ok:
        raise ValueError("ключи берутся из файла или с адреса https без логина")
    return _load_json(asyncio.run(_fetch_keys(source)))


def _verify_receipt(args: argparse.Namespace) -> int:
    """Проверка одной квитанции по открытым ключам. Секрет и база не нужны:
    так её проверяет покупатель или третья сторона в споре."""
    from rubl402 import receipts

    try:
        receipt = _load_json(_read_limited_file(args.receipt, RECEIPT_FILE_MAX_BYTES))
    except ValueError as exc:
        return _fail(f"Квитанция не прочитана: {exc}. Квитанция НЕ верна.")
    try:
        keys = _read_keys(args.keys)
    except ValueError as exc:
        return _fail(f"Ключи не прочитаны: {exc}. Квитанция НЕ верна.")
    if isinstance(receipt, dict) and isinstance(receipt.get(receipts.META_KEY), dict):
        receipt = receipt[receipts.META_KEY]  # подан весь _meta ответа
    valid = receipts.verify(receipt, keys)
    detail = receipts.verify_detail(receipt, keys)
    for name in _SIGNATURES:
        print(f"Подпись {name}: {'верна' if detail.get(name) is True else 'НЕ верна'}")
    body = receipt.get("body") if isinstance(receipt, dict) else None
    if isinstance(body, dict):
        if not valid:
            print("Поля ниже взяты из файла и подписями НЕ подтверждены:")
        live = body.get("livemode")
        money = (
            "настоящие"
            if live is True
            else "ненастоящие (тестовый режим)"
            if live is False
            else "не указано"
        )
        print(
            f"Ключ: {_plain(receipt.get('key_id'))}\n"
            f"Шлюз: {_plain(body.get('gateway'))}\n"
            f"Квитанция № {_plain(body.get('seq'))}\n"
            f"Сумма: {_rubles(body.get('amount_kopecks'))}\n"
            f"Деньги: {money}"
        )
    if not valid:
        print(
            "Итог: квитанция НЕ верна — нужны все три подписи, а alg и key_id "
            "должны совпадать со списком ключей."
        )
        return EXIT_FAIL
    print("Итог: квитанция верна, все три подписи сошлись.")
    return 0


def _owner(args):
    try:
        path = load_settings().db_path
        if not Path(path).is_file():
            print("База шлюза не найдена", file=sys.stderr)
            return 1
        ledger = Ledger(path)
        try:
            if args.command == "release-payment":
                if args.intent_id is not None:
                    row = ledger.payment_by_row(_positive_id(args.intent_id))
                else:
                    row = ledger.payment(args.payment_id)
                if row is not None and ledger.release_payment(
                    row.row_id,
                    intent=args.intent_id is not None,
                    older_than=datetime.now(UTC) - CREATING_TTL,
                    reason=args.reason,
                ):
                    print(
                        f"Строка {row.row_id} освобождена. Поздняя оплата с известным ID будет проверена."
                    )
                    return 0
                print("Платёж не найден, закрыт или намерение ещё не просрочено")
                return 1
            desired = args.command == "approve"
            aid = _positive_id(args.approval_id)
            decision = ledger.apply_approval(aid, desired)
            if decision.payload is None:
                print("Согласование не найдено")
                return 1
            label = "подтверждено" if decision.approved else "отклонено"
            print(
                f"Согласование {aid}: {label}"
                + (" (счёт отозван)" if decision.reason == "revoked" else "")
            )
            return 0 if desired == decision.approved else 1
        finally:
            ledger.close()
    except (ValueError, OverflowError, sqlite3.Error, OSError):
        print(
            "Не удалось выполнить команду: проверьте номер и доступность базы",
            file=sys.stderr,
        )
        return 1


def _positive_id(raw):
    if (
        not raw.isascii()
        or not raw.isdecimal()
        or len(raw) > 19
        or not 0 < int(raw) < 2**63
    ):
        raise ValueError("Непригодный номер")
    return int(raw)


def _revoke(args: argparse.Namespace) -> int:
    try:
        settings = load_settings()
    except ValueError as exc:
        return _fail(str(exc))
    if not Path(settings.db_path).is_file():
        return _fail(f"нет файла базы {settings.db_path}")
    ledger = Ledger(settings.db_path)
    try:
        found = ledger.revoke_account(args.account_id)
    finally:
        ledger.close()
    if not found:
        print(f"счёта {args.account_id} нет")
        return 1
    print(f"ключ счёта {args.account_id} отозван")
    return 0


def _init(args):
    from rubl402.onboard import onboard
    from rubl402.upstream import UpstreamError

    try:
        settings = load_settings()
        return asyncio.run(
            onboard(
                settings,
                args.upstream,
                args.output or settings.prices_path,
                yes=args.yes,
                force=args.force,
            )
        )
    except FileExistsError:
        return _fail(
            "Прайс уже существует. Укажите --output для другого файла или --force для замены."
        )
    except UpstreamError:
        return _fail(
            "Не удалось получить каталог продавца. Проверьте конечный адрес и доступ."
        )
    except (OSError, ValueError, EOFError):
        return _fail(
            "Не удалось настроить прайс. Проверьте настройки, адрес, каталог и путь записи."
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rubl402")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="создать прайс по каталогу MCP продавца")
    init.add_argument("--upstream", required=True)
    init.add_argument("--output", help="путь прайса; по умолчанию PRICES_PATH")
    init.add_argument("--yes", action="store_true", help="записать без вопроса")
    init.add_argument(
        "--force", action="store_true", help="заменить существующий прайс"
    )
    init.set_defaults(run=_init)
    serve = sub.add_parser("serve", help="запустить шлюз")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(run=_serve)
    demo = sub.add_parser("demo", help="демо-стенд с заглушкой платёжного провайдера")
    demo.add_argument("--host", default="127.0.0.1")
    demo.add_argument("--port", type=int, default=8000)
    demo.set_defaults(run=_demo)
    saas = sub.add_parser("saas", help="сервис для многих продавцов")
    saas.add_argument("--host", default="127.0.0.1")
    saas.add_argument("--port", type=int, default=8000)
    saas.add_argument(
        "--data-dir", required=True, help="папка control.db и данных продавцов"
    )
    saas.set_defaults(run=_saas)
    revoke = sub.add_parser("revoke", help="отозвать ключ покупателя")
    revoke.add_argument("account_id", type=int)
    revoke.set_defaults(run=_revoke)
    check = sub.add_parser(
        "check-receipts", help="проверить подписи и целостность журнала квитанций"
    )
    check.add_argument("--db", help="база шлюза; по умолчанию DB_PATH")
    check.set_defaults(run=_check_receipts)
    export = sub.add_parser(
        "export-anchor", help="выгрузить заверение журнала в блокчейне"
    )
    export.add_argument("--db", help="база шлюза; по умолчанию DB_PATH")
    export.add_argument("--out", default=".", help="папка для файлов")
    which = export.add_mutually_exclusive_group()
    which.add_argument("--seq", type=int, help="заверение по квитанции с этим номером")
    which.add_argument("--all", action="store_true", help="все заверения")
    export.set_defaults(run=_export_anchor)
    verify = sub.add_parser(
        "verify-receipt", help="проверить квитанцию по открытым ключам, без секрета"
    )
    verify.add_argument("receipt", help="файл квитанции (JSON)")
    verify.add_argument(
        "--keys",
        required=True,
        help="файл с открытыми ключами или адрес https://…"
        "/.well-known/rubl402-receipt-keys.json",
    )
    verify.set_defaults(run=_verify_receipt)
    for name, help_text in (
        ("approve", "подтвердить компенсацию"),
        ("reject", "отклонить компенсацию"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("approval_id")
        command.set_defaults(run=_owner)
    release = sub.add_parser(
        "release-payment", help="освободить резерв после проверки в кабинете"
    )
    choice = release.add_mutually_exclusive_group(required=True)
    choice.add_argument("payment_id", nargs="?")
    choice.add_argument(
        "--intent-id", help="локальный номер просроченного намерения без внешнего ID"
    )
    release.add_argument(
        "--reason", default="Проверено владельцем в кабинете платёжного провайдера"
    )
    release.set_defaults(run=_owner)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
