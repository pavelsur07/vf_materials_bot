"""Доступ к группам личного аккаунта через MTProto."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from pydantic import BaseModel, SecretStr
from telethon import TelegramClient, errors, types
from telethon.sessions import StringSession

from vashfindir.core.exceptions import IntegrationError


class Group(BaseModel):
    id: int
    title: str


class GroupMessage(BaseModel):
    group: Group
    date: datetime
    text: str
    link: str | None


class TelegramAccount:
    def __init__(self, api_id: int, api_hash: SecretStr, session: SecretStr) -> None:
        self._session = StringSession(session.get_secret_value())
        self._client = TelegramClient(
            self._session,
            api_id,
            api_hash.get_secret_value(),
            flood_sleep_threshold=0,
            device_model="Ваш Финдир • Поиск",
        )
        self._peers: dict[int, Any] = {}

    async def connect(self) -> None:
        await self._client.connect()

    async def disconnect(self) -> None:
        await self._client.disconnect()

    async def login(
        self, display: Callable[[str], None], password: Callable[[], Awaitable[str]]
    ) -> SecretStr:
        qr = await self._client.qr_login()
        display(qr.url)
        try:
            await qr.wait()
        except errors.SessionPasswordNeededError:
            await self._client.sign_in(password=await password())
        return SecretStr(self._session.save())

    async def logout(self) -> None:
        if not await self._client.log_out():
            raise IntegrationError("Telegram не подтвердил завершение сеанса.")

    async def groups(self) -> list[Group]:
        if not await self.authorized():
            raise IntegrationError("Сессия недействительна. Выполните login заново.")
        self._peers.clear()
        groups = []
        async for dialog in self._client.iter_dialogs(ignore_migrated=True):
            entity = dialog.entity
            if (
                not dialog.is_group
                or not isinstance(entity, (types.Chat, types.Channel))
                or entity.left
                or getattr(entity, "broadcast", False)
            ):
                continue
            self._peers[dialog.id] = entity
            groups.append(Group(id=dialog.id, title=dialog.title))
        return groups

    async def messages(self, group: Group, query: str, limit: int) -> list[GroupMessage]:
        peer = self._peers[group.id]
        results = []
        async for msg in self._client.iter_messages(peer, limit=limit, search=query or None):
            if not msg.message:
                continue
            link = None
            if isinstance(peer, types.Channel):
                path = peer.username or f"c/{peer.id}"
                link = f"https://t.me/{path}/{msg.id}"
            results.append(GroupMessage(group=group, date=msg.date, text=msg.message, link=link))
        return results

    async def authorized(self) -> bool:
        return await self._client.get_me() is not None


def describe_account_error(exc: Exception) -> str:
    if isinstance(exc, errors.FloodWaitError):
        return f"Лимит Telegram. Повторите через {exc.seconds} с."
    if isinstance(exc, errors.PasswordHashInvalidError):
        return "Неверный пароль. Повторите подключение."
    if isinstance(exc, TimeoutError):
        return "Время ожидания истекло. Повторите попытку."
    if isinstance(exc, IntegrationError):
        return str(exc)
    return "Не удалось выполнить запрос. Проверьте подключение и настройки Telegram."
