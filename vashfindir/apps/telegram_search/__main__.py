import argparse
import asyncio
import logging
import os
import sys
from getpass import getpass
from pathlib import Path

import qrcode  # type: ignore[import-untyped]  # qrcode 8.x lacks py.typed
from pydantic import SecretStr
from telethon import errors

from vashfindir.core.config import get_settings
from vashfindir.core.exceptions import IntegrationError, UseCaseError
from vashfindir.integrations.telegram_account import TelegramAccount
from vashfindir.modules.telegram_search.use_cases import ReadGroups, read_groups_use_case


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Группы личного аккаунта Telegram")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="Войти по QR-коду")
    commands.add_parser("logout", help="Завершить сеанс")
    commands.add_parser("groups", help="Показать ID и названия групп")
    for name, description in (("read", "Последние сообщения"), ("search", "Поиск по тексту")):
        sub = commands.add_parser(name, help=description)
        sub.add_argument("--group", type=int, action="append", required=True, help="ID из groups")
        sub.add_argument("--limit", type=int, default=20, help="Всего сообщений (1–100)")
        if name == "search":
            sub.add_argument("query", help="Текст запроса")
    args = parser.parse_args()
    if not 1 <= getattr(args, "limit", 20) <= 100:
        parser.error("--limit должен быть от 1 до 100")
    return args


def display_qr(url: str) -> None:
    code = qrcode.QRCode(border=4)
    code.add_data(url)
    sys.stdout.write("Telegram → Настройки → Устройства → Подключить устройство\n")
    code.print_ascii(out=sys.stdout, tty=sys.stdout.isatty(), invert=True)
    sys.stdout.flush()


async def password() -> str:
    return await asyncio.to_thread(getpass, "Пароль двухэтапной проверки Telegram: ")


def save_session(path: Path, session: SecretStr) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, "x", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        file.write(session.get_secret_value())


def safe_text(value: str) -> str:
    return "".join(c if c.isprintable() or c == "\n" else " " for c in value)


async def run(args: argparse.Namespace) -> None:
    settings = get_settings()
    if not settings.telegram_api_id or not settings.telegram_api_hash.get_secret_value().strip():
        raise UseCaseError("Укажите TELEGRAM_API_ID и TELEGRAM_API_HASH в локальном .env.")
    path = Path.home() / ".vashfindir" / "telegram.session"
    try:
        session = SecretStr(await asyncio.to_thread(path.read_text))
    except FileNotFoundError:
        session = SecretStr("")
    if not session and args.command != "login":
        raise UseCaseError("Сначала выполните login.")
    account = TelegramAccount(settings.telegram_api_id, settings.telegram_api_hash, session)
    try:
        await account.connect()
        if args.command == "login":
            if session:
                if await account.authorized():
                    sys.stdout.write("Аккаунт уже подключён.\n")
                    return
                await asyncio.to_thread(path.unlink)
            key = await account.login(display_qr, password)
            try:
                await asyncio.to_thread(save_session, path, key)
            except OSError:
                await account.logout()
                raise
            sys.stdout.write("Аккаунт подключён.\n")
        elif args.command == "logout":
            if await account.authorized():
                await account.logout()
            await asyncio.to_thread(path.unlink)
            sys.stdout.write("Сессия удалена.\n")
        elif args.command == "groups":
            for group in await account.groups():
                sys.stdout.write(f"{group.id}  {safe_text(group.title)}\n")
        else:
            request = ReadGroups(
                group_ids=args.group, query=getattr(args, "query", None), limit=args.limit
            )
            messages = await read_groups_use_case(account, request)
            if not messages:
                sys.stdout.write("Сообщений с текстом не найдено.\n")
            for msg in messages:
                sys.stdout.write(
                    f"{msg.date.astimezone():%d.%m.%Y %H:%M}  "
                    f"{safe_text(msg.group.title)}  {msg.link or ''}\n"
                    f"{safe_text(msg.text)}\n\n"
                )
    finally:
        await account.disconnect()


def main() -> None:
    logging.getLogger("telethon").setLevel(logging.ERROR)
    try:
        asyncio.run(run(parse_args()))
    except (IntegrationError, UseCaseError) as exc:
        sys.exit(str(exc))
    except errors.FloodWaitError as exc:
        sys.exit(f"Лимит Telegram. Повторите через {exc.seconds} с.")
    except errors.PasswordHashInvalidError:
        sys.exit("Неверный пароль двухэтапной проверки.")
    except TimeoutError:
        sys.exit("Время ожидания истекло. Повторите команду.")
    except errors.RPCError as exc:
        sys.exit(f"Ошибка Telegram ({type(exc).__name__}).")
    except (ValueError, OSError, EOFError) as exc:
        sys.exit(f"Проверьте настройки, файл сессии и подключение ({type(exc).__name__}).")


if __name__ == "__main__":
    main()
