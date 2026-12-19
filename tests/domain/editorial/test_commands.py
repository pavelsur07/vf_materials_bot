import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.core.config import EditorialClient, Settings
from vashfindir.db.models import ApiClient
from vashfindir.domain.editorial.commands import configure_clients, digest


async def test_token_keeps_custom_permissions_and_other_clients(session: AsyncSession) -> None:
    clients = [
        EditorialClient(
            id=name,
            token_digest=digest(name),
            scopes=["editorial:read"],
            daily_limit=1,
            daily_budget=5,
            variant_limit=1,
        )
        for name in ("fin-dir-site", "other")
    ]
    await configure_clients(session, Settings(editorial_clients=clients, editorial_api_token="new"))
    site = await session.get(ApiClient, "fin-dir-site")
    other = await session.get(ApiClient, "other")
    assert site.token_digest == digest("new")
    assert site.scopes == ["editorial:read"] and site.daily_budget == 5
    assert other.token_digest == digest("other") and other.enabled


async def test_reject_lead_token(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="distinct"):
        await configure_clients(
            session, Settings(editorial_api_token="lead", lead_api_token="lead")
        )
