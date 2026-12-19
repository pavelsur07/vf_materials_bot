from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import String, case, cast, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from vashfindir.db.models import (
    ApiClient,
    EditorialCommand,
    EditorialCover,
    EditorialLimits,
    EditorialPreparation,
)
from vashfindir.db.models import (
    GenerationAttempt as Attempt,
)
from vashfindir.db.models import (
    SlideGeneration as Slide,
)
from vashfindir.domain.jobs import utcnow


class ClientLimits(BaseModel):
    client_id: str
    daily_limit: int
    daily_budget: int
    variant_limit: int
    commands: int
    reserved: int
    custom: bool


async def get_clients(session: AsyncSession, currency: str) -> list[ClientLimits]:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    usage = (
        select(
            EditorialCommand.client_id,
            func.count().label("commands"),
            func.sum(
                case((EditorialCommand.currency == currency, EditorialCommand.reserved), else_=0)
            ).label("reserved"),
        )
        .where(EditorialCommand.created_at >= start)
        .group_by(EditorialCommand.client_id)
        .subquery()
    )
    rows = await session.execute(
        select(ApiClient, EditorialLimits, usage.c.commands, usage.c.reserved)
        .outerjoin(EditorialLimits, EditorialLimits.client_id == ApiClient.id)
        .outerjoin(usage, usage.c.client_id == ApiClient.id)
        .where(ApiClient.enabled.is_(True))
        .order_by(ApiClient.id)
    )
    result = []
    for client, custom, count, reserved in rows:
        limits = custom or client
        result.append(
            ClientLimits(
                client_id=client.id,
                daily_limit=limits.daily_limit,
                daily_budget=limits.daily_budget,
                variant_limit=limits.variant_limit,
                commands=count or 0,
                reserved=reserved or 0,
                custom=custom is not None,
            )
        )
    return result


class AttemptInfo(BaseModel):
    stage: str
    attempt_no: int
    model: str
    error_code: str | None
    amount_minor: int | None
    currency: str
    input_tokens: int | None
    output_tokens: int | None


class HistoryItem(BaseModel):
    resource_id: str
    client_id: str
    stage: str
    model: str
    status: str
    version: str
    started: datetime
    error: str | None
    code: str | None
    job_id: int | None
    amount: int | None
    currency: str | None
    calls: int
    tokens: int
    detail_id: str | None
    attempts: list[AttemptInfo] = []


class ModelUsage(BaseModel):
    model: str
    stage: str
    calls: int
    tokens: int
    currency: str | None
    amount: int | None
    unknown: int


class Report(BaseModel):
    rows: list[HistoryItem]
    total: int
    failed: int
    active: int
    page: int
    pages: int
    models: list[ModelUsage]
    costs: dict[str, int]


def _history(start: datetime) -> Subquery:
    # Each row represents one requested resource even when a repair or alt was needed.
    charges = (
        select(
            Attempt.job_id,
            func.count().label("calls"),
            func.sum(
                func.coalesce(Attempt.input_tokens, 0) + func.coalesce(Attempt.output_tokens, 0)
            ).label("tokens"),
            func.sum(Attempt.amount_minor).label("amount"),
            func.max(Attempt.currency).label("currency"),
            func.max(Attempt.error_code).label("issue"),
        )
        .group_by(Attempt.job_id)
        .subquery()
    )

    def editorial(row: type[EditorialPreparation] | type[EditorialCover], stage: str) -> Any:
        source = select(
            row.id.label("resource_id"),
            EditorialPreparation.client_id,
            literal(stage).label("stage"),
            row.model,
            row.status,
            row.prompt_version.label("version"),
            row.created_at.label("started"),
            row.error_code.label("error"),
            charges.c.issue.label("code"),
            row.job_id,
            charges.c.amount,
            charges.c.currency,
            func.coalesce(charges.c.calls, 0).label("calls"),
            func.coalesce(charges.c.tokens, 0).label("tokens"),
            row.request_id.label("detail_id"),
        ).select_from(row)
        if row is EditorialCover:
            source = source.join(
                EditorialPreparation, EditorialPreparation.id == EditorialCover.preparation_id
            )
        return source.outerjoin(charges, charges.c.job_id == row.job_id).where(
            row.created_at >= start
        )

    slides = select(
        cast(Slide.id, String),
        literal("Админка"),
        literal("slides"),
        Slide.model,
        case(
            (Slide.status == "ready", "succeeded"),
            (Slide.status == "generating", "running"),
            else_=Slide.status,
        ),
        cast(Slide.style_version, String),
        Slide.created_at,
        case((Slide.status == "failed", "slide_failed")),
        literal(None),
        literal(None),
        literal(None),
        literal(None),
        literal(0),
        literal(0),
        literal(None),
    ).where(Slide.created_at >= start)
    return union_all(
        editorial(EditorialPreparation, "prepare"), editorial(EditorialCover, "cover"), slides
    ).subquery()


async def get_report(
    session: AsyncSession, days: int, page: int, errors: bool, stage: str
) -> Report:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    events = _history(start)
    c = events.c
    selected = select(events)
    if stage:
        selected = selected.where(c.stage == stage)
    problem = or_(c.error.is_not(None), c.code.is_not(None))
    if errors:
        selected = selected.where(problem)
    items = selected.subquery()
    total, failed, active = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(items.c.status.in_(["failed", "outcome_unknown"])),
                func.count().filter(items.c.status.in_(["queued", "running"])),
            ).select_from(items)
        )
    ).one()
    pages = max(1, (total + 19) // 20)
    page = min(max(1, page), pages)
    rows = await session.execute(
        selected.order_by(c.started.desc(), c.stage, c.resource_id.desc())
        .limit(20)
        .offset((page - 1) * 20)
    )
    history_items = [HistoryItem.model_validate(r) for r in rows.mappings()]
    jobs = {r.job_id: r for r in history_items if r.job_id is not None}
    if jobs:
        attempts = await session.scalars(
            select(Attempt).where(Attempt.job_id.in_(list(jobs))).order_by(Attempt.attempt_no)
        )
        for attempt in attempts:
            jobs[attempt.job_id].attempts.append(
                AttemptInfo.model_validate(attempt, from_attributes=True)
            )
    models = []
    costs: dict[str, int] = {}
    history = await session.execute(
        select(
            Attempt.model,
            Attempt.stage,
            Attempt.currency,
            func.count().label("calls"),
            func.sum(Attempt.amount_minor).label("amount"),
            func.count().filter(Attempt.amount_minor.is_(None)).label("unknown"),
            func.sum(
                func.coalesce(Attempt.input_tokens, 0) + func.coalesce(Attempt.output_tokens, 0)
            ).label("tokens"),
        )
        .where(Attempt.started_at >= start)
        .group_by(Attempt.model, Attempt.stage, Attempt.currency)
        .order_by(Attempt.model)
    )
    for entry in history.mappings():
        usage = ModelUsage.model_validate(entry)
        models.append(usage)
        if usage.currency and usage.amount is not None:
            costs[usage.currency] = costs.get(usage.currency, 0) + usage.amount
    slide_rows = await session.execute(
        select(Slide.model, func.count())
        .where(Slide.created_at >= start)
        .group_by(Slide.model)
        .order_by(Slide.model)
    )
    for model, count in slide_rows:
        models.append(
            ModelUsage(
                model=model,
                stage="slides",
                calls=count,
                tokens=0,
                currency=None,
                amount=None,
                unknown=count,
            )
        )
    return Report(
        rows=history_items,
        total=total,
        failed=failed,
        active=active,
        page=page,
        pages=pages,
        models=models,
        costs=costs,
    )
