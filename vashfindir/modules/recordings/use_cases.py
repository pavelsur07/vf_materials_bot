import asyncio
import logging
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.core.exceptions import UseCaseError
from vashfindir.db.models import RecordingFile
from vashfindir.domain.jobs import utcnow
from vashfindir.domain.recordings import (
    SYNC_BATCH_FILES,
    ParticipantData,
    get_recording,
    last_sync_at,
    list_due_files,
    mark_file_failed,
    mark_file_stored,
    replace_participants,
    storage_key,
    upsert_recording,
    upsert_recording_file,
)
from vashfindir.integrations.s3_storage import S3Storage
from vashfindir.integrations.zoom import ZoomClient, ZoomError, ZoomMeetingRecording, ZoomUser
from vashfindir.modules.recordings.dto import DiscoveryResult

logger = logging.getLogger(__name__)

ZOOM_SOURCE = "zoom"
_ZOOM_FILE_READY = "completed"
# Сколько дней простоя опрос догоняет сам; за более старым — команда загрузки истории.
MAX_CATCH_UP_DAYS = 30
# ponytail: фиксированный запас под SQLite и логи на том же диске; вынести в настройки,
# если диск сервера меньше или временный каталог переедет на отдельный том
_DISK_RESERVE_BYTES = 1 << 30


class SyncRecordingsUseCase:
    """Завести карточки облачных записей Zoom и перенести их файлы в S3."""

    def __init__(
        self,
        zoom: ZoomClient,
        storage: S3Storage,
        *,
        lookback_days: int,
        tmp_dir: Path,
    ) -> None:
        self._zoom = zoom
        self._storage = storage
        self._lookback_days = lookback_days
        self._tmp_dir = tmp_dir

    async def execute(self, session: AsyncSession) -> bool:
        """Сверить последние дни и перенести пачку файлов; True — файлы ещё остались."""
        today = utcnow().date()
        date_from = today - timedelta(days=self._lookback_days)
        last_sync = await last_sync_at(session)
        if last_sync is not None and last_sync.date() < date_from:
            # Опрос простаивал дольше обычного окна (worker был выключен, Zoom
            # отказывал): догоняем с последнего успешного запуска, иначе записи
            # за время простоя не попали бы в архив никогда.
            oldest = today - timedelta(days=MAX_CATCH_UP_DAYS)
            if last_sync.date() < oldest:
                logger.warning(
                    "Recordings sync was idle for more than %s days; older recordings need "
                    "python -m vashfindir.apps.worker.backfill_recordings <date>",
                    MAX_CATCH_UP_DAYS,
                )
            date_from = max(last_sync.date(), oldest)
        await self.discover(session, date_from=date_from, date_to=today)
        return await self.transfer(session)

    async def discover(
        self,
        session: AsyncSession,
        *,
        date_from: date,
        date_to: date,
        include_inactive: bool = False,
    ) -> DiscoveryResult:
        """Завести карточки и файлы за период, ничего не скачивая.

        include_inactive — обойти и деактивированных пользователей Zoom (для истории).
        """
        try:
            users = await self._zoom.list_users(include_inactive=include_inactive)
        except ZoomError as error:
            raise UseCaseError(f"zoom: {error}") from error
        if not users:
            # У аккаунта всегда есть владелец: пустой список — сбой, а не «записей нет».
            raise UseCaseError("zoom: no users returned")

        found = 0
        failed_users: list[str] = []
        last_error: ZoomError | None = None
        for user in users:
            try:
                meetings = await self._zoom.list_recordings(
                    user.id, date_from=date_from, date_to=date_to
                )
            except ZoomError as error:
                # У пользователя может не быть прав на облачную запись: это не повод
                # бросать остальных. В лог — только код: текст Zoom может содержать email.
                logger.warning(
                    "Zoom recordings listing failed for user %s: %s", user.id, error.code
                )
                failed_users.append(user.id)
                last_error = error
                continue
            for meeting in meetings:
                await self._register(session, user, meeting)
            found += len(meetings)

        if len(failed_users) == len(users):
            raise UseCaseError(f"zoom: all users failed: {last_error}")
        return DiscoveryResult(recordings=found, failed_users=failed_users)

    async def transfer(self, session: AsyncSession) -> bool:
        """Перенести до SYNC_BATCH_FILES файлов; True — стоит сразу запустить ещё раз."""
        due = await list_due_files(session, now=utcnow(), limit=SYNC_BATCH_FILES + 1)
        stored = 0
        for file in due[:SYNC_BATCH_FILES]:
            stored += await self._transfer_file(session, file)
        # Если не перенеслось ничего, сбой общий (S3, права Zoom): немедленный повтор
        # без пауз перекачал бы впустую весь архив. Следующий запуск — по расписанию.
        return stored > 0 and len(due) > SYNC_BATCH_FILES

    async def _register(
        self, session: AsyncSession, user: ZoomUser, meeting: ZoomMeetingRecording
    ) -> None:
        recording = await upsert_recording(
            session,
            source=ZOOM_SOURCE,
            external_id=meeting.uuid,
            topic=meeting.topic,
            started_at=_naive_utc(meeting.start_time),
            duration_minutes=meeting.duration,
            host_name=" ".join(filter(None, (user.first_name, user.last_name))) or None,
            host_email=user.email or None,
        )
        for item in meeting.recording_files:
            # Файл, который Zoom ещё обрабатывает, подберём при следующем опросе.
            if item.status == _ZOOM_FILE_READY and item.id and item.download_url:
                await upsert_recording_file(
                    session,
                    recording,
                    external_id=item.id,
                    file_type=item.file_type,
                    file_extension=item.file_extension,
                    size_bytes=item.file_size,
                    download_url=item.download_url,
                )
        # Фиксируем до сетевого запроса участников: открытая запись держит блокировку
        # SQLite, а остальные сервисы ждут её не дольше busy_timeout.
        await session.commit()

        if recording.participants_synced_at is not None:
            return
        try:
            people = await self._zoom.list_participants(meeting.uuid)
        except ZoomError as error:
            logger.warning(
                "Zoom participants request failed for recording %s: %s", recording.id, error.code
            )
            return
        await replace_participants(
            session,
            recording,
            [ParticipantData(name=p.name, email=p.user_email or None) for p in people],
        )
        await session.commit()

    async def _transfer_file(self, session: AsyncSession, file: RecordingFile) -> bool:
        # ponytail: файл целиком на диске; при нехватке места — потоковая multipart-загрузка
        path = self._tmp_dir / f"{file.id}.part"
        try:
            recording = await get_recording(session, file.recording_id)
            if recording is None:
                raise UseCaseError("recording is missing")
            key = storage_key(recording, file)
            # Каталог только для владельца: во время переноса в нём лежит запись целиком.
            await asyncio.to_thread(self._tmp_dir.mkdir, mode=0o700, parents=True, exist_ok=True)
            free = (await asyncio.to_thread(shutil.disk_usage, self._tmp_dir)).free
            if free < file.size_bytes + _DISK_RESERVE_BYTES:
                # Заполненный диск остановил бы запись в SQLite у всех сервисов.
                raise UseCaseError(f"not enough disk space: need={file.size_bytes}, free={free}")
            size = await self._zoom.download(file.download_url, path)
            if file.size_bytes and file.size_bytes != size:
                raise UseCaseError(f"size mismatch: zoom={file.size_bytes}, downloaded={size}")
            await self._storage.upload_file(path, key)
            stored = await self._storage.size(key)
            if stored != size:
                raise UseCaseError(f"size mismatch: downloaded={size}, stored={stored}")
            await mark_file_stored(session, file, storage_key=key, size_bytes=size)
        except Exception as exc:
            # Любой сбой переноса — повод повторить позже, а не уронить всю пачку.
            logger.warning("Recording file %s transfer failed: %s", file.id, exc)
            await mark_file_failed(session, file, str(exc), now=utcnow())
            return False
        finally:
            await asyncio.to_thread(path.unlink, missing_ok=True)
        return True


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
