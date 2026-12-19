import re
from collections.abc import AsyncIterator

import bcrypt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from vashfindir.apps.admin.app import create_admin_app
from vashfindir.core.config import Settings
from vashfindir.db.models import ApiClient, Base, EditorialLimits, EditorialPrompt, SlideGeneration
from vashfindir.domain.editorial.commands import configure_clients

ROOT = "/admin/ai-services"


def csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match[1]


@pytest.fixture
async def admin() -> AsyncIterator:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(
        admin_secret_key="test-key",
        admin_password_hash=bcrypt.hashpw(b"test", bcrypt.gensalt(rounds=4)).decode(),
        editorial_api_token="private-token",
        editorial_text_model="gpt-6.1-terra",
    )
    async with factory() as s:
        await configure_clients(s, settings)
    app = create_admin_app(settings, factory)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://testserver"
    ) as client:
        assert (await client.get(ROOT)).status_code == 303
        login = await client.get("/admin/login")
        assert (
            await client.post(
                "/admin/login",
                data=dict(username="admin", password="test", csrf_token=csrf(login.text)),
            )
        ).status_code == 303
        yield client, factory, settings
    await engine.dispose()


async def test_history_and_safe_errors(admin):
    client, factory, _ = admin
    page = await client.get(ROOT)
    assert page.status_code == 200 and "ИИ-сервисы" in page.text
    assert "За этот период задач нет" in page.text
    async with factory() as s:
        for i in range(21):
            s.add(
                SlideGeneration(
                    plot="secret-plot",
                    prompt="secret-prompt",
                    negative_prompt="",
                    model="test-image-model",
                    style_id="test",
                    style_version=1,
                    status="failed" if i == 0 else "ready",
                    error="secret-error",
                )
            )
        await s.commit()
    page = await client.get(ROOT + "?tab=history&service=slides")
    assert "test-image-model" in page.text and "Далее" in page.text
    errors = await client.get(ROOT + "?tab=errors")
    assert "slide_failed" in errors.text
    assert "secret-" not in errors.text and "private-token" not in errors.text
    assert (
        "Ошибок за этот период нет" in (await client.get(ROOT + "?tab=errors&service=cover")).text
    )


async def test_prompt_versions_and_csrf(admin):
    client, factory, _ = admin
    path = ROOT + "/prompts/prepare"
    form = {"body": "Проверяй смысл статьи <b>тест</b>", "revision": "0"}
    assert (await client.post(path, data=form)).status_code == 403
    initial = await client.get(ROOT + "?tab=prompts")
    assert "редактор делового издания" in initial.text
    form["csrf_token"] = csrf(initial.text)
    result = await client.post(path, data=form)
    stale = await client.post(path, data=form)
    assert "notice=stale" in stale.headers["location"]
    page = await client.get(result.headers["location"])
    assert "admin-1" in page.text and "&lt;b&gt;" in page.text
    assert "редактор делового издания" in (await client.get(ROOT + "?tab=prompts&revision=0")).text
    assert "Approved scene" in (await client.get(ROOT + "?tab=prompts&stage=cover")).text
    async with factory() as session:
        assert len((await session.scalars(select(EditorialPrompt))).all()) == 1


async def test_client_limits_round_trip(admin):
    client, factory, settings = admin
    url = ROOT + "/limits/fin-dir-site/"
    page = await client.get(ROOT + "?tab=limits")
    assert "500.00" in page.text and "private-token" not in page.text
    data = dict(daily_budget="42.50", daily_limit=3, variant_limit=2)
    assert (await client.post(url + "save", data=data)).status_code == 403
    data["csrf_token"] = csrf(page.text)
    assert (
        "invalid"
        in (await client.post(url + "save", data=data | {"daily_limit": 0})).headers["location"]
    )
    assert (await client.post(url + "save", data=data)).status_code == 303
    async with factory() as session:
        await configure_clients(session, settings)
        limits = await session.get(EditorialLimits, "fin-dir-site")
        assert limits.daily_budget == 4250
        assert (await session.get(ApiClient, "fin-dir-site")).daily_budget == 50000
    after = await client.get(ROOT + "?tab=limits")
    assert "42.50" in after.text
    assert (
        await client.post(url + "reset", data={"csrf_token": csrf(after.text)})
    ).status_code == 303
    assert "500.00" in (await client.get(ROOT + "?tab=limits")).text
