import asyncio
import logging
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
        await self.discover(
            session, date_from=today - timedelta(days=self._lookback_days), date_to=today
        )
        return await self.transfer(session)

    async def discover(
        self, session: AsyncSession, *, date_from: date, date_to: date
    ) -> DiscoveryResult:
        """Завести карточки и файлы за период, ничего не скачивая."""
        try:
            users = await self._zoom.list_users()
        except ZoomError as error:
            raise UseCaseError(f"zoom: {error}") from error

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

        if users and len(failed_users) == len(users):
            raise UseCaseError(f"zoom: all users failed: {last_error}")
        return DiscoveryResult(recordings=found, failed_users=failed_users)

    async def transfer(self, session: AsyncSession) -> bool:
        """Перенести до SYNC_BATCH_FILES файлов; True — остались ещё, нужен новый запуск."""
        due = await list_due_files(session, now=utcnow(), limit=SYNC_BATCH_FILES + 1)
        for file in due[:SYNC_BATCH_FILES]:
            await self._transfer_file(session, file)
        return len(due) > SYNC_BATCH_FILES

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

    async def _transfer_file(self, session: AsyncSession, file: RecordingFile) -> None:
        # ponytail: файл целиком на диске; при нехватке места — потоковая multipart-загрузка
        path = self._tmp_dir / f"{file.id}.part"
        try:
            recording = await get_recording(session, file.recording_id)
            if recording is None:
                raise UseCaseError("recording is missing")
            key = storage_key(recording, file)
            await asyncio.to_thread(self._tmp_dir.mkdir, parents=True, exist_ok=True)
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
        finally:
            await asyncio.to_thread(path.unlink, missing_ok=True)


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
