from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.apps.worker.handlers import (
    build_recordings_handler,
    build_recordings_use_case,
    schedule_recordings_sync,
)
from vashfindir.core.config import Settings
from vashfindir.db.models import Job
from vashfindir.domain.jobs import JobStatus, claim_due_job, enqueue_job, utcnow
from vashfindir.domain.recordings import RECORDINGS_SYNC_JOB
from vashfindir.modules.recordings.use_cases import SyncRecordingsUseCase

RECORDINGS = {
    "zoom_account_id": "acc",
    "zoom_client_id": "cid",
    "zoom_client_secret": "sec",
    "s3_endpoint_url": "https://storage.yandexcloud.net",
    "s3_region": "ru-central1",
    "s3_bucket": "vf-recordings",
    "s3_access_key_id": "key",
    "s3_secret_access_key": "secret",
}


def _use_case_returning(files_remain: bool) -> MagicMock:
    use_case = MagicMock()
    use_case.execute = AsyncMock(return_value=files_remain)
    return use_case


async def _claimed_job(session: AsyncSession) -> Job:
    await enqueue_job(session, RECORDINGS_SYNC_JOB)
    job = await claim_due_job(session)
    assert job is not None
    return job


async def _pending_jobs(session: AsyncSession) -> list[Job]:
    result = await session.scalars(
        select(Job).where(Job.type == RECORDINGS_SYNC_JOB, Job.status == JobStatus.PENDING)
    )
    return list(result)


async def test_handler_requeues_itself_when_files_remain(session: AsyncSession) -> None:
    job = await _claimed_job(session)
    use_case = _use_case_returning(True)

    await build_recordings_handler(use_case)(job, session)

    use_case.execute.assert_awaited_once_with(session)
    assert not session.in_transaction()  # новая задача зафиксирована, а не ждёт коммита
    pending = await _pending_jobs(session)
    assert len(pending) == 1
    # Небольшая задержка пропускает вперёд задачи, которые сверка создаёт между запусками.
    assert timedelta(0) < pending[0].run_at - utcnow() <= timedelta(seconds=10)
    assert pending[0].id != job.id


async def test_handler_does_not_requeue_when_done(session: AsyncSession) -> None:
    job = await _claimed_job(session)

    await build_recordings_handler(_use_case_returning(False))(job, session)

    assert await _pending_jobs(session) == []


async def test_schedule_creates_single_job_in_15_minutes(session: AsyncSession) -> None:
    await schedule_recordings_sync(session)
    # Следующий шаг сверки открывает свою транзакцию: наша должна быть закрыта.
    assert not session.in_transaction()
    await schedule_recordings_sync(session)

    jobs = (await session.scalars(select(Job).where(Job.type == RECORDINGS_SYNC_JOB))).all()
    assert len(jobs) == 1
    assert timedelta(minutes=14) < jobs[0].run_at - utcnow() <= timedelta(minutes=15)


async def test_schedule_waits_while_sync_is_running(session: AsyncSession) -> None:
    await _claimed_job(session)

    await schedule_recordings_sync(session)

    assert await _pending_jobs(session) == []


def test_use_case_is_built_from_settings_without_network() -> None:
    use_case = build_recordings_use_case(Settings.model_validate(RECORDINGS), MagicMock())

    assert isinstance(use_case, SyncRecordingsUseCase)
