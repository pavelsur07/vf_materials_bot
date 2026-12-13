import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from vashfindir.apps.admin.app import create_admin_app
from vashfindir.apps.admin.auth import hash_password
from vashfindir.core.config import Settings
from vashfindir.integrations.telegram_account import Group, GroupMessage, TelegramAccount
from vashfindir.modules.telegram_search.admin import AdminTelegram


def settings() -> Settings:
    return Settings(
        telegram_api_id=1,
        telegram_api_hash=SecretStr("private-hash"),
        admin_username="admin",
        admin_secret_key="example",
        admin_password_hash=hash_password("test"),
    )


def token(html: str) -> str:
    return re.findall('name="csrf_token" value="([^"]+)"', html)[0]


def test_admin_telegram(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_admin_app(settings(), MagicMock())
    service: AdminTelegram = app.state.telegram_search
    service.path = tmp_path / "telegram.session"
    account = AsyncMock(spec=TelegramAccount)
    group = Group(id=-12, title="Бизнес")
    account.groups.return_value = [group]
    account.messages.return_value = [
        GroupMessage(group=group, date=datetime.now(UTC), text="<script>заказ</script>", link=None)
    ]
    monkeypatch.setattr(service, "account", lambda session: account)
    url = "/admin/telegram"
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get(url, follow_redirects=False).status_code == 303
        client.post(
            "/admin/login",
            data={
                "username": "admin",
                "password": "test",
                "csrf_token": token(client.get("/admin/login").text),
            },
            follow_redirects=False,
        )
        page = client.get(url)
        assert "Подключить по QR-коду" in page.text
        assert "private-hash" not in page.text
        assert client.post(url + "/login").status_code == 403
        csrf = {"csrf_token": token(page.text)}
        service.save(SecretStr("sensitive-session"))
        assert b"sensitive-session" not in service.path.read_bytes()
        page = client.post(url + "/search", data={**csrf, "query": "заказ", "group": "-12"})
        assert "no-store" in page.headers["cache-control"]
        assert "&lt;script&gt;заказ" in page.text
        account.messages.assert_awaited_once_with(group, "заказ", 20)
        client.post(url + "/logout", data=csrf)
        account.logout.assert_awaited_once()
        assert not service.path.exists()


async def test_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    service = AdminTelegram(settings(), tmp_path / "telegram.session")
    account = AsyncMock(spec=TelegramAccount)
    ready = asyncio.Event()

    async def login(
        display: Callable[[str], None], password: Callable[[], Awaitable[str]]
    ) -> SecretStr:
        display("tg://example")
        ready.set()
        assert await password() == "correct"
        return SecretStr("saved")

    account.login.side_effect = login
    monkeypatch.setattr(service, "account", lambda session: account)
    await service.execute("login")
    await asyncio.wait_for(ready.wait(), 1)
    assert service.password is not None
    await service.execute("password", password="correct")
    assert service.task
    await service.task
    assert service.cipher.decrypt(service.path.read_bytes()) == b"saved"
    assert not service.qr and service.password is None
    account.disconnect.assert_awaited_once()
