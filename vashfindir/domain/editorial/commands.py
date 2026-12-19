import hashlib
import json
from datetime import datetime
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.core.config import EditorialClient, Settings
from vashfindir.db.models import (
    ApiClient,
    EditorialCommand,
    EditorialCover,
    EditorialLimits,
    EditorialPreparation,
)
from vashfindir.domain.editorial.contracts import EditorialError, Generate, Prepare, Receipt
from vashfindir.domain.editorial.settings import prompt_version
from vashfindir.domain.jobs import enqueue_job, utcnow

ROOT = "/api/v1/editorial"
PREPARE = "editorial.prepare"
COVER = "editorial.cover"
CLEANUP = "editorial.cleanup"


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _configured_clients(settings: Settings) -> list[EditorialClient]:
    token = settings.editorial_api_token.get_secret_value()
    if not token.strip():
        return settings.editorial_clients

    token_digest = digest(token)
    clients = list(settings.editorial_clients)
    for index, client in enumerate(clients):
        if client.id == "fin-dir-site":
            # Keep explicit restrictions and the owner of existing preparations on rotation.
            clients[index] = client.model_copy(update={"token_digest": token_digest})
        elif client.token_digest == token_digest:
            raise ValueError("editorial credentials must be distinct")
    if not any(client.id == "fin-dir-site" for client in clients):
        clients.append(
            EditorialClient(
                id="fin-dir-site",
                token_digest=token_digest,
                scopes=["editorial:read", "editorial:prepare", "editorial:generate_cover"],
                daily_limit=10,
                daily_budget=50_000,
                variant_limit=3,
            )
        )
    return clients


async def configure_clients(session: AsyncSession, settings: Settings) -> None:
    async with session.begin():
        await session.execute(update(ApiClient).values(enabled=False))
        for config in _configured_clients(settings):
            if config.token_digest in (digest(settings.api_token), digest(settings.lead_api_token)):
                raise ValueError("editorial credentials must be distinct")
            values = config.model_dump()
            await session.execute(
                insert(ApiClient)
                .values(**values, enabled=True)
                .on_conflict_do_update(index_elements=["id"], set_={**values, "enabled": True})
            )


async def authenticate(session: AsyncSession, token: str, scope: str) -> ApiClient:
    client = await session.scalar(
        select(ApiClient).where(
            ApiClient.token_digest == digest(token), ApiClient.enabled.is_(True)
        )
    )
    if not client or not token:
        raise EditorialError("invalid_token", 401)
    if "editorial:" + scope not in client.scopes:
        raise EditorialError("insufficient_scope", 403)
    return client


def check_resource(
    item: EditorialPreparation | EditorialCover | None, now: datetime, ready: bool = False
) -> None:
    if item is None:
        raise EditorialError("not_found", 404)
    if item.expires_at and item.expires_at <= now:
        raise EditorialError("expired", 410)
    if ready and item.status != "succeeded":
        if item.finished_at:
            raise EditorialError("resource_failed", 409)
        name = "cover" if isinstance(item, EditorialCover) else "preparation"
        raise EditorialError(name + "_not_ready", 409, True)


async def submit(
    session: AsyncSession,
    settings: Settings,
    client: ApiClient,
    key: str,
    data: Prepare | Generate,
    parent: str | None,
) -> tuple[Receipt, bool]:
    now = utcnow()
    is_cover = isinstance(data, Generate)
    operation = "cover" if is_cover else "preparation"
    fingerprint = digest(json.dumps([operation, parent, data.model_dump()], sort_keys=True))
    uid = str(uuid4())
    alt = settings.editorial_alt_cost if settings.editorial_alt_model else 0
    cost = settings.editorial_cover_cost if is_cover else settings.editorial_text_cost
    # Reserve both text calls up front so validation repair cannot exceed the limit.
    reserve = cost + alt if is_cover else cost * 2
    stmt = insert(EditorialCommand).values(
        client_id=client.id,
        key=key,
        operation=operation,
        fingerprint=fingerprint,
        resource_id=uid,
        created_at=now,
        reserved=reserve,
        unit_cost=cost,
        currency=settings.editorial_currency,
        tariff_version=settings.editorial_tariff_version,
    )
    created = await session.scalar(
        stmt.on_conflict_do_nothing(index_elements=["client_id", "key"]).returning(
            EditorialCommand.resource_id
        )
    )
    if not created:
        old = await session.get(EditorialCommand, (client.id, key))
        if old is None or old.fingerprint != fingerprint:
            raise EditorialError("idempotency_conflict", 409)
        uid = old.resource_id
    receipt = Receipt(
        id=uid,
        resource="cover" if is_cover else "preparation",
        status_url=f"{ROOT}/{operation}s/{uid}",
    )
    if not created:
        return receipt, False
    count, total, currencies = (
        await session.execute(
            select(
                func.count(),
                func.sum(EditorialCommand.reserved),
                func.count(EditorialCommand.currency.distinct()),
            ).where(
                EditorialCommand.client_id == client.id,
                EditorialCommand.created_at
                >= now.replace(hour=0, minute=0, second=0, microsecond=0),
            )
        )
    ).one()
    limits = await session.get(EditorialLimits, client.id) or client
    if count > limits.daily_limit:
        raise EditorialError("rate_limited", 429, True)
    if currencies > 1 or (total and total > limits.daily_budget):
        raise EditorialError("budget_exceeded", 429)
    if isinstance(data, Prepare):
        job = await enqueue_job(session, PREPARE, {"id": uid})
        session.add(
            EditorialPreparation(
                id=uid,
                job_id=job.id,
                created_at=now,
                client_id=client.id,
                article_id=data.article_id,
                article_version=data.article_version,
                body_sha256=digest(data.body),
                input_json=data.model_dump_json(exclude_none=False),
                model=settings.editorial_text_model,
                prompt_version=await prompt_version(session, "prepare"),
            )
        )
    else:
        prep = await session.scalar(
            select(EditorialPreparation).where(
                EditorialPreparation.id == parent, EditorialPreparation.client_id == client.id
            )
        )
        if prep is None:
            raise EditorialError("not_found", 404)
        check_resource(prep, now, True)
        if prep.next_variant > limits.variant_limit:
            raise EditorialError("rate_limited", 429)
        job = await enqueue_job(session, COVER, {"id": uid})
        session.add(
            EditorialCover(
                id=uid,
                job_id=job.id,
                created_at=now,
                preparation_id=prep.id,
                variant=prep.next_variant,
                approved_story=data.approved_story,
                model=settings.image_provider_model,
                prompt_version=await prompt_version(session, "cover"),
                alt_model=settings.editorial_alt_model if alt else None,
                alt_cost=alt,
                object_key=f"editorial/{client.id}/{prep.id}/{uid}.png",
            )
        )
        prep.next_variant += 1
    return receipt, True
