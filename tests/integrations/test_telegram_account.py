from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import SecretStr
from telethon import errors, types

from vashfindir.integrations.telegram_account import Group, TelegramAccount


async def test_only_active_groups_and_message_links() -> None:
    with patch("vashfindir.integrations.telegram_account.TelegramClient") as factory:
        account = TelegramAccount(1, SecretStr("hash"), SecretStr(""))
    client = factory.return_value
    client.get_me = AsyncMock()
    peer = MagicMock(spec=types.Channel, left=False, broadcast=False, id=45, username=None)
    client.iter_dialogs.return_value.__aiter__.return_value = [
        SimpleNamespace(id=-1000000000045, entity=peer, is_group=True, title="Группа"),
        SimpleNamespace(entity=object(), is_group=False),
        SimpleNamespace(entity=MagicMock(spec=types.Chat, left=True), is_group=True),
        SimpleNamespace(
            entity=MagicMock(spec=types.Channel, left=False, broadcast=True), is_group=True
        ),
    ]
    groups = await account.groups()
    assert groups == [Group(id=-1000000000045, title="Группа")]
    client.iter_messages.return_value.__aiter__.return_value = [
        SimpleNamespace(message=None),
        SimpleNamespace(id=12, date=datetime.now(UTC), message="смета"),
    ]
    messages = await account.messages(groups[0], "", 10)
    client.iter_messages.assert_called_once_with(peer, limit=10, search=None)
    assert [m.link for m in messages] == ["https://t.me/c/45/12"]


async def test_login_with_second_factor() -> None:
    with patch("vashfindir.integrations.telegram_account.TelegramClient") as factory:
        account = TelegramAccount(1, SecretStr("hash"), SecretStr(""))
    client = factory.return_value
    client.qr_login = AsyncMock()
    client.qr_login.return_value.wait.side_effect = errors.SessionPasswordNeededError(request=None)
    client.sign_in = AsyncMock()
    await account.login(MagicMock(), AsyncMock(return_value="password"))
    client.sign_in.assert_awaited_once_with(password="password")
