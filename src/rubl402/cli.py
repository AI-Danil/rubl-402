"""Команды: rubl402 serve, rubl402 demo, rubl402 saas, rubl402 revoke."""

import argparse
import asyncio
import fcntl
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from rubl402.cashier import CREATING_TTL
from rubl402.config import load_settings
from rubl402.ledger import Ledger
from rubl402.notify import TelegramError, TelegramNotifier

LOCAL_BINDS = ("127.0.0.1", "localhost", "::1")
EXIT_FAIL = 2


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
                settings, probe_yookassa=True, bind_host=args.host, bind_port=args.port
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
    """Проверка журнала квитанций: подписи, нумерация и связь каждой с предыдущей."""
    from rubl402.receipts import ReceiptSigner, check_chain

    try:
        path = args.db or load_settings().db_path
        secret = os.environ.get("RECEIPT_SECRET_KEY") or os.environ.get(
            "SAAS_SECRET_KEY"
        )
        keys = ReceiptSigner(secret).public_keys()
    except ValueError as exc:
        return _fail(str(exc))
    if not Path(path).is_file():
        return _fail("База шлюза не найдена")
    ledger = Ledger(path)
    try:
        chain = ledger.receipts()
    finally:
        ledger.close()
    broken = check_chain(chain, keys)
    if broken is not None:
        return _fail(
            f"Журнал квитанций расходится на записи {broken} из {len(chain)}: "
            "подпись неверна, запись изменена или пропущена."
        )
    print(f"Квитанций: {len(chain)}. Подписи верны, журнал цел.")
    return 0


def _export_anchor(args: argparse.Namespace) -> int:
    """Последнее заверение журнала — двумя файлами для клиента OpenTimestamps."""
    from rubl402.anchor import ots_file
    from rubl402.receipts import canonical

    try:
        path = args.db or load_settings().db_path
    except ValueError as exc:
        return _fail(str(exc))
    if not Path(path).is_file():
        return _fail("База шлюза не найдена")
    ledger = Ledger(path)
    try:
        anchor = ledger.last_anchor()
        receipt = ledger.receipt_by_seq(anchor["seq"]) if anchor else None
    finally:
        ledger.close()
    if anchor is None or receipt is None:
        return _fail("Журнал ещё не заверялся")
    out = Path(args.out)
    try:
        out.mkdir(parents=True, exist_ok=True)
        body = out / f"receipt-{anchor['seq']}.json"
        body.write_bytes(canonical(receipt["body"]))
        proof = out / f"{body.name}.ots"
        proof.write_bytes(ots_file(bytes.fromhex(anchor["hash"]), anchor["proof"]))
    except OSError:
        return _fail(f"нет доступа к папке: {out}")
    print(
        f"Квитанция № {anchor['seq']}, заверена {anchor['created_at']:%Y-%m-%d %H:%M} UTC "
        f"через {anchor['calendar']}.\nПроверка: ots verify {proof}\n"
        "Блокчейн подтверждает запись через несколько часов; до этого сначала "
        f"выполните: ots upgrade {proof}"
    )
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
        "export-anchor", help="выгрузить последнее заверение журнала в блокчейне"
    )
    export.add_argument("--db", help="база шлюза; по умолчанию DB_PATH")
    export.add_argument("--out", default=".", help="папка для двух файлов")
    export.set_defaults(run=_export_anchor)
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
