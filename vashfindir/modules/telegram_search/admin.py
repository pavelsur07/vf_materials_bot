import asyncio
import base64
import hashlib
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr

from vashfindir.core.config import Settings
from vashfindir.core.exceptions import UseCaseError
from vashfindir.integrations.telegram_account import (
    Group,
    GroupMessage,
    TelegramAccount,
    describe_account_error,
)
from vashfindir.modules.telegram_search.use_cases import ReadGroups, read_groups_use_case


class AdminTelegram:
    """Один аккаунт для однопроцессной админки. Запросы к сессии идут последовательно."""

    def __init__(self, settings: Settings, path: Path = Path("data/telegram.session")) -> None:
        self.settings = settings
        self.path = path
        key = hashlib.sha256(b"telegram-session\0" + settings.admin_secret_key.encode()).digest()
        self.cipher = Fernet(base64.urlsafe_b64encode(key))
        self.lock = asyncio.Lock()
        self.task: asyncio.Task[None] | None = None
        self.qr = ""
        self.password: asyncio.Future[str] | None = None
        self.error = ""

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.telegram_api_id
            and self.settings.admin_secret_key
            and self.settings.telegram_api_hash.get_secret_value().strip()
        )

    @property
    def pending(self) -> bool:
        return self.task is not None and not self.task.done()

    def account(self, session: SecretStr) -> TelegramAccount:
        return TelegramAccount(
            self.settings.telegram_api_id, self.settings.telegram_api_hash, session
        )

    def save(self, session: SecretStr) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        encrypted = self.cipher.encrypt(session.get_secret_value().encode())
        tmp = self.path.with_suffix(".session.tmp")
        tmp.write_bytes(encrypted)
        tmp.replace(self.path)

    async def close(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def display(self, url: str) -> None:
        self.qr = url

    async def ask_password(self) -> str:
        self.qr = ""
        self.password = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(self.password, 120)
        finally:
            self.password = None

    async def _login(self) -> None:
        try:
            account = self.account(SecretStr(""))
            try:
                await account.connect()
                key = await account.login(self.display, self.ask_password)
                try:
                    await asyncio.to_thread(self.save, key)
                except OSError:
                    await account.logout()
                    raise
            finally:
                await account.disconnect()
        except Exception as exc:
            self.error = describe_account_error(exc)
        finally:
            self.qr = ""

    async def execute(
        self, action: str, search: ReadGroups | None = None, password: str = ""
    ) -> tuple[list[Group], list[GroupMessage]]:
        async with self.lock:
            if not self.configured:
                return [], []
            if self.pending:
                if action == "cancel":
                    await self.close()
                elif action == "password" and self.password and not self.password.done():
                    self.password.set_result(password)
                return [], []
            if action == "login":
                self.error = ""
            try:
                if not await asyncio.to_thread(self.path.exists):
                    if action == "login":
                        self.task = asyncio.create_task(self._login())
                    return [], []
                data = await asyncio.to_thread(self.path.read_bytes)
                account = self.account(SecretStr(self.cipher.decrypt(data).decode()))
                try:
                    await account.connect()
                    if not await account.authorized():
                        await asyncio.to_thread(self.path.unlink)
                        self.error = "Сессия истекла. Подключите аккаунт заново."
                        return [], []
                    if action == "logout":
                        await account.logout()
                        await asyncio.to_thread(self.path.unlink)
                        self.error = ""
                        return [], []
                    groups = await account.groups()
                    self.error = ""
                    messages = await read_groups_use_case(account, search, groups) if search else []
                    return groups, messages
                finally:
                    await account.disconnect()
            except InvalidToken:
                self.error = "Не удалось расшифровать сессию. Проверьте ADMIN_SECRET_KEY."
            except UseCaseError as exc:
                self.error = str(exc)
                return groups, []
            except Exception as exc:
                self.error = describe_account_error(exc)
            return [], []
