import logging
from datetime import timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.db.models import (
    EditorialCommand,
    EditorialCover,
    EditorialPreparation,
    EditorialUsage,
    GenerationAttempt,
    Job,
)
from vashfindir.domain.editorial.commands import CLEANUP, COVER, PREPARE
from vashfindir.domain.editorial.lifecycle import Resource, finish
from vashfindir.domain.jobs import JobStatus, enqueue_job, ensure_scheduled, utcnow
from vashfindir.integrations.s3_storage import S3Storage


async def _recover(session: AsyncSession, storage: S3Storage, row: Resource, job: Job) -> None:
    if row.status == "succeeded":
        job.status = JobStatus.DONE
        job.last_error = None
        return
    attempt = await session.scalar(
        select(GenerationAttempt)
        .where(GenerationAttempt.job_id == job.id)
        .order_by(GenerationAttempt.id.desc())
    )
    if not attempt:
        replacement = await enqueue_job(session, job.type, {"id": row.id})
        row.job_id = replacement.id
        row.status = "queued"
        row.started_at = None
        return
    if isinstance(row, EditorialCover) and row.size_bytes:
        key = row.object_key
        await session.commit()
        try:
            size = await storage.cover_size(key)
        except Exception:
            logging.getLogger(__name__).warning("Cover recovery pending, job=%s", job.id)
            return
        if size != row.size_bytes:
            await finish(session, row, "storage_error")
            return
        await finish(session, row)
        job.status = JobStatus.DONE
        job.last_error = None
        return
    await finish(session, row, "provider_outcome_unknown")


async def _purge(session: AsyncSession) -> None:
    now = utcnow()
    await session.execute(
        update(EditorialPreparation)
        .where(
            EditorialPreparation.finished_at <= now - timedelta(hours=23),
            EditorialPreparation.input_json.is_not(None),
        )
        .values(input_json=None)
    )
    await session.execute(
        update(EditorialPreparation)
        .where(
            EditorialPreparation.expires_at <= now,
            EditorialPreparation.suggestions_json.is_not(None),
        )
        .values(suggestions_json=None)
    )
    attempts = await session.scalars(
        select(GenerationAttempt).where(GenerationAttempt.finished_at <= now - timedelta(days=90))
    )
    for attempt in attempts:
        usage = insert(EditorialUsage).values(
            day=attempt.started_at.date(),
            model=attempt.model,
            currency=attempt.currency,
            cost_source=attempt.cost_source,
            calls=1,
            amount_minor=attempt.amount_minor or 0,
        )
        await session.execute(
            usage.on_conflict_do_update(
                set_={
                    "calls": EditorialUsage.calls + 1,
                    "amount_minor": EditorialUsage.amount_minor + usage.excluded.amount_minor,
                }
            )
        )
        await session.delete(attempt)
    await session.flush()
    await session.execute(
        delete(EditorialUsage).where(EditorialUsage.day < (now - timedelta(days=365)).date())
    )
    await session.execute(
        delete(EditorialCover).where(
            EditorialCover.finished_at <= now - timedelta(days=90),
            EditorialCover.approved_story.is_(None),
        )
    )
    await session.execute(
        delete(EditorialPreparation).where(
            EditorialPreparation.finished_at <= now - timedelta(days=90),
            ~select(EditorialCover.id)
            .where(EditorialCover.preparation_id == EditorialPreparation.id)
            .exists(),
        )
    )
    await session.execute(delete(EditorialCommand).where(EditorialCommand.purge_at <= now))


class EditorialMaintenance:
    def __init__(self, storage: S3Storage):
        self.storage = storage

    async def reconcile(self, session: AsyncSession) -> None:
        # The single worker marks interrupted jobs failed before running reconcilers.
        for model in (EditorialPreparation, EditorialCover):
            rows = (
                await session.execute(
                    select(model, Job)
                    .join(Job, Job.id == model.job_id)
                    .where(
                        Job.status == JobStatus.FAILED,
                        Job.type.in_([COVER, PREPARE]),
                        model.status.in_(["queued", "running", "succeeded"]),
                    )
                )
            ).all()
            for row, job in rows:
                await _recover(session, self.storage, row, job)
                await session.commit()
        await ensure_scheduled(session, CLEANUP, timedelta(minutes=15))
        await session.commit()

    async def cleanup(self, job: Job, session: AsyncSession) -> None:
        async with session.begin():
            await _purge(session)
        rows = (
            await session.scalars(
                select(EditorialCover).where(
                    EditorialCover.expires_at <= utcnow(),
                    EditorialCover.approved_story.is_not(None),
                )
            )
        ).all()
        await session.commit()
        errors = 0
        for row in rows:
            try:
                await self.storage.delete_cover(row.object_key)
            except Exception:
                errors += 1
                continue
            row.approved_story = None
            row.alt = None
            await session.commit()
        if errors:
            raise RuntimeError("editorial object cleanup pending")
