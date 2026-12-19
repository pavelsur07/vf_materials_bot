import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.db.models import ApiClient, EditorialLimits, EditorialPrompt
from vashfindir.domain.jobs import utcnow

type Stage = Literal["prepare", "cover"]
BUILTIN: dict[Stage, str] = {"prepare": "v2", "cover": "v1"}


class PromptEdit(BaseModel):
    revision: int = Field(ge=0, le=2_000_000_000)
    body: str = Field(min_length=10, max_length=12000, pattern=r"\S")


class LimitEdit(BaseModel):
    daily_limit: int = Field(gt=0, le=1_000_000)
    daily_budget: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    variant_limit: int = Field(gt=0, le=10000)


async def prompt_version(session: AsyncSession, stage: Stage) -> str:
    latest = await session.scalar(
        select(func.max(EditorialPrompt.revision)).where(EditorialPrompt.stage == stage)
    )
    return f"admin-{latest}" if latest else BUILTIN[stage]


async def custom_prompt(session: AsyncSession, stage: Stage, version: str) -> str | None:
    if not version.startswith("admin-"):
        return None
    return (
        await session.scalars(
            select(EditorialPrompt.body).where(
                EditorialPrompt.stage == stage, EditorialPrompt.revision == int(version[6:])
            )
        )
    ).one()


async def default_prompt(stage: Stage) -> str:
    folder = "preparation" if stage == "prepare" else "cover"
    path = Path(__file__).parents[2] / "prompts" / "editorial" / folder / f"{BUILTIN[stage]}.md"
    return await asyncio.to_thread(path.read_text, encoding="utf-8")


async def list_prompts(session: AsyncSession, stage: Stage) -> list[EditorialPrompt]:
    return list(
        await session.scalars(
            select(EditorialPrompt)
            .where(EditorialPrompt.stage == stage)
            .order_by(EditorialPrompt.revision.desc())
            .limit(20)
        )
    )


async def publish_prompt(
    session: AsyncSession, stage: Stage, edit: PromptEdit, author: str
) -> bool:
    async with session.begin():
        current = await session.scalar(
            select(func.max(EditorialPrompt.revision)).where(EditorialPrompt.stage == stage)
        )
        if (current or 0) != edit.revision:
            return False
        # The unique constraint also handles concurrent saves from two open forms.
        statement = insert(EditorialPrompt).values(
            stage=stage,
            revision=edit.revision + 1,
            body=edit.body.strip(),
            author=author,
            created_at=utcnow(),
        )
        return (
            await session.scalar(statement.on_conflict_do_nothing().returning(EditorialPrompt.id))
            is not None
        )


async def save_limits(
    session: AsyncSession, client_id: str, edit: LimitEdit | None, author: str
) -> bool:
    async with session.begin():
        client = await session.get(ApiClient, client_id)
        if not client or not client.enabled:
            return False
        if edit is None:
            await session.execute(
                delete(EditorialLimits).where(EditorialLimits.client_id == client_id)
            )
        else:
            values = {
                "daily_limit": edit.daily_limit,
                "daily_budget": int(edit.daily_budget * 100),
                "variant_limit": edit.variant_limit,
                "author": author,
                "updated_at": utcnow(),
            }
            await session.execute(
                insert(EditorialLimits)
                .values(client_id=client_id, **values)
                .on_conflict_do_update(index_elements=["client_id"], set_=values)
            )
        return True
