"""Команды: rubl402 serve, rubl402 revoke."""

import argparse
import fcntl
import sys
from pathlib import Path

from rubl402.config import load_settings
from rubl402.ledger import Ledger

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

    try:
        app = build_app(settings, probe_yookassa=True)
    except (ValueError, OSError) as exc:
        return _fail(f"не удалось собрать сервис: {exc}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rubl402")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="запустить шлюз")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(run=_serve)
    revoke = sub.add_parser("revoke", help="отозвать ключ покупателя")
    revoke.add_argument("account_id", type=int)
    revoke.set_defaults(run=_revoke)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
