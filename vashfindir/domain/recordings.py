from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.db.models import Job, Recording, RecordingFile, RecordingParticipant
from vashfindir.domain.jobs import JobStatus, utcnow

RECORDINGS_SYNC_JOB = "recordings_sync"
RECORDINGS_SYNC_INTERVAL = timedelta(minutes=15)
SYNC_BATCH_FILES = 5

_RETRY_BASE = timedelta(minutes=15)
_RETRY_MAX = timedelta(hours=24)
_ERROR_MAX_LENGTH = 4000


class RecordingFileStatus(StrEnum):
    PENDING = "pending"
    STORED = "stored"
    FAILED = "failed"


class ParticipantData(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = ""
    email: str | None = None


async def upsert_recording(
    session: AsyncSession,
    *,
    source: str,
    external_id: str,
    topic: str,
    started_at: datetime,
    duration_minutes: int,
    host_name: str | None,
    host_email: str | None,
) -> Recording:
    existing = await session.scalar(
        select(Recording).where(Recording.source == source, Recording.external_id == external_id)
    )
    if existing is not None:
        return existing
    recording = Recording(
        source=source,
        external_id=external_id,
        topic=topic,
        started_at=started_at,
        duration_minutes=duration_minutes,
        host_name=host_name,
        host_email=host_email,
    )
    session.add(recording)
    await session.flush()
    return recording


async def upsert_recording_file(
    session: AsyncSession,
    recording: Recording,
    *,
    external_id: str,
    file_type: str,
    file_extension: str,
    size_bytes: int,
    download_url: str,
) -> RecordingFile:
    existing = await session.scalar(
        select(RecordingFile).where(
            RecordingFile.recording_id == recording.id,
            RecordingFile.external_id == external_id,
        )
    )
    if existing is not None:
        # Пока файл не перенесён, Zoom может сменить ссылку или пересобрать сам файл
        # (тогда меняется и размер, с которым сверяется скачанное). У сохранённого
        # файла размер уже фактический.
        if existing.status != RecordingFileStatus.STORED:
            existing.download_url = download_url
            existing.size_bytes = size_bytes
        return existing
    file = RecordingFile(
        recording_id=recording.id,
        external_id=external_id,
        file_type=file_type,
        file_extension=file_extension,
        size_bytes=size_bytes,
        download_url=download_url,
        status=RecordingFileStatus.PENDING,
        attempts=0,
        next_attempt_at=utcnow(),
    )
    session.add(file)
    await session.flush()
    return file


async def replace_participants(
    session: AsyncSession, recording: Recording, people: Sequence[ParticipantData]
) -> None:
    # Zoom отдаёт строку на каждое подключение: один человек, зашедший с ноутбука
    # и телефона или переподключившийся, приходит несколько раз.
    unique: dict[str, ParticipantData] = {}
    for person in people:
        name = person.name.strip()
        email = (person.email or "").strip()
        key = email.casefold() or name.casefold()
        if key and key not in unique:
            unique[key] = ParticipantData(name=name, email=email or None)

    await session.execute(
        delete(RecordingParticipant).where(RecordingParticipant.recording_id == recording.id)
    )
    session.add_all(
        RecordingParticipant(recording_id=recording.id, name=person.name, email=person.email)
        for person in unique.values()
    )
    recording.participants_synced_at = utcnow()
    await session.flush()


async def list_due_files(
    session: AsyncSession, *, now: datetime, limit: int
) -> list[RecordingFile]:
    result = await session.scalars(
        select(RecordingFile)
        .where(
            RecordingFile.status != RecordingFileStatus.STORED,
            RecordingFile.next_attempt_at <= now,
        )
        .order_by(RecordingFile.next_attempt_at, RecordingFile.id)
        .limit(limit)
    )
    return list(result)


async def mark_file_stored(
    session: AsyncSession, file: RecordingFile, *, storage_key: str, size_bytes: int
) -> None:
    file.status = RecordingFileStatus.STORED
    file.storage_key = storage_key
    file.size_bytes = size_bytes
    file.stored_at = utcnow()
    file.error = None
    await session.commit()


async def mark_file_failed(
    session: AsyncSession, file: RecordingFile, error: str, *, now: datetime
) -> None:
    file.status = RecordingFileStatus.FAILED
    file.attempts += 1
    file.error = error[:_ERROR_MAX_LENGTH]
    file.next_attempt_at = now + retry_delay(file.attempts)
    await session.commit()


async def get_recording(session: AsyncSession, recording_id: int) -> Recording | None:
    return await session.get(Recording, recording_id)


async def get_recording_file(session: AsyncSession, file_id: int) -> RecordingFile | None:
    return await session.get(RecordingFile, file_id)


async def list_recordings(
    session: AsyncSession, *, limit: int = 100, offset: int = 0
) -> list[Recording]:
    result = await session.scalars(
        select(Recording)
        .order_by(Recording.started_at.desc(), Recording.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result)


async def last_sync_at(session: AsyncSession) -> datetime | None:
    """Плановое время последнего успешно завершённого опроса; None — ещё не было."""
    result: datetime | None = await session.scalar(
        select(func.max(Job.run_at)).where(
            Job.type == RECORDINGS_SYNC_JOB, Job.status == JobStatus.DONE
        )
    )
    return result


async def count_files_by_status(session: AsyncSession) -> dict[str, int]:
    counts = {status.value: 0 for status in RecordingFileStatus}
    result = await session.execute(
        select(RecordingFile.status, func.count()).group_by(RecordingFile.status)
    )
    counts.update((status, count) for status, count in result.all())
    return counts


def retry_delay(attempts: int) -> timedelta:
    # Сдвиг ограничен: 15 мин × 2**999 переполнил бы timedelta раньше, чем сработает min().
    return min(_RETRY_BASE * (1 << min(max(attempts, 1) - 1, 7)), _RETRY_MAX)


def storage_key(recording: Recording, file: RecordingFile) -> str:
    # В ключе только идентификаторы: тема и имена — персональные данные, а
    # расширение приходит от Zoom и не должно уводить объект в другой «каталог».
    extension = file.file_extension.lower() if file.file_extension.isalnum() else "bin"
    started = recording.started_at
    return f"recordings/{started:%Y}/{started:%m}/{recording.id}/{file.id}.{extension}"
