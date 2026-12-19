from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.db.models import (
    EditorialCommand,
    EditorialCover,
    EditorialPreparation,
    GenerationAttempt,
)
from vashfindir.domain.jobs import utcnow

type Resource = EditorialCover | EditorialPreparation


async def command_for(session: AsyncSession, row: Resource) -> EditorialCommand:
    return (
        await session.scalars(
            select(EditorialCommand).where(
                EditorialCommand.resource_id == row.id,
                EditorialCommand.operation == "cover"
                if isinstance(row, EditorialCover)
                else EditorialCommand.operation == "preparation",
            )
        )
    ).one()


async def finish(session: AsyncSession, row: Resource, error: str | None = None) -> None:
    now = utcnow()
    row.status = (
        "succeeded"
        if not error
        else ("outcome_unknown" if error == "provider_outcome_unknown" else "failed")
    )
    row.finished_at = now
    row.expires_at = now + timedelta(days=30)
    row.error_code = error
    row.retryable = error in {"provider_unavailable", "invalid_model_output", "storage_error"}
    if error:
        row.request_id = str(uuid4())
    command = await command_for(session, row)
    command.purge_at = now + timedelta(days=90)
    attempts = await session.scalars(
        select(GenerationAttempt).where(GenerationAttempt.job_id == row.job_id)
    )
    cost = 0
    for attempt in attempts:
        if attempt.phase == "dispatching":
            attempt.phase = "unknown"
            attempt.error_code = "provider_outcome_unknown"
            attempt.finished_at = now
        if attempt.amount_minor is None:
            cost += (
                row.alt_cost
                if isinstance(row, EditorialCover) and attempt.stage == "alt"
                else command.unit_cost
            )
        else:
            cost += attempt.amount_minor
    command.reserved = cost


def record_attempt(
    row: Resource, command: EditorialCommand, stage: str, number: int
) -> GenerationAttempt:
    cover = row if isinstance(row, EditorialCover) else None
    return GenerationAttempt(
        preparation_id=cover.preparation_id if cover else row.id,
        cover_id=cover.id if cover else None,
        job_id=row.job_id,
        stage=stage,
        attempt_no=number,
        model=cover.alt_model if cover and stage == "alt" else row.model,
        prompt_version=row.prompt_version,
        phase="dispatching",
        started_at=utcnow(),
        currency=command.currency,
        tariff_version=command.tariff_version,
        cost_source="unknown",
    )


def received(attempt: GenerationAttempt, cost: int, provider_id: str | None) -> None:
    attempt.phase = "received"
    attempt.finished_at = utcnow()
    attempt.provider_request_id = provider_id
    attempt.amount_minor = cost
    attempt.cost_source = "estimated"
