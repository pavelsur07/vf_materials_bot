import stat
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.core.exceptions import UseCaseError
from vashfindir.db.models import Recording, RecordingFile, RecordingParticipant
from vashfindir.domain.jobs import complete_job, enqueue_job, utcnow
from vashfindir.domain.recordings import RECORDINGS_SYNC_JOB
from vashfindir.integrations.zoom import (
    ZoomError,
    ZoomMeetingRecording,
    ZoomParticipant,
    ZoomRecordingFile,
    ZoomUser,
)
from vashfindir.modules.recordings import use_cases
from vashfindir.modules.recordings.dto import DiscoveryResult
from vashfindir.modules.recordings.use_cases import SyncRecordingsUseCase


class _DiskUsage:
    def __init__(self, free: int) -> None:
        self.free = free


@pytest.fixture(autouse=True)
def _plenty_of_disk_space(monkeypatch: pytest.MonkeyPatch) -> None:
    # Тесты не должны зависеть от того, сколько места на диске у разработчика.
    monkeypatch.setattr(use_cases.shutil, "disk_usage", lambda _path: _DiskUsage(free=1 << 40))


async def _done_sync(session: AsyncSession, *, days_ago: int) -> None:
    job = await enqueue_job(
        session, RECORDINGS_SYNC_JOB, run_at=utcnow() - timedelta(days=days_ago)
    )
    await complete_job(session, job)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# Синхронные обёртки: тестовым двойникам незачем уводить работу с файлами в поток.
def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _leftovers(directory: Path) -> list[Path]:
    return list(directory.iterdir())


class FakeZoom:
    def __init__(self) -> None:
        self.users = [
            ZoomUser(id="u1", email="anna@example.com", first_name="Анна", last_name="Иванова")
        ]
        self.inactive_users: list[ZoomUser] = []
        self.recordings: dict[str, list[ZoomMeetingRecording]] = {}
        self.participants: dict[str, list[ZoomParticipant]] = {}
        self.content: dict[str, bytes] = {}
        self.failing_users: set[str] = set()
        self.error_code = "http_400"
        self.users_error: str | None = None
        self.participants_error: str | None = None
        self.download_error: str | None = None
        self.downloads = 0
        self.participant_calls = 0
        self.requested: list[tuple[str, date, date]] = []

    async def list_users(self, *, include_inactive: bool = False) -> list[ZoomUser]:
        if self.users_error:
            raise ZoomError(self.users_error)
        return self.users + (self.inactive_users if include_inactive else [])

    async def list_recordings(
        self, user_id: str, *, date_from: date, date_to: date
    ) -> list[ZoomMeetingRecording]:
        self.requested.append((user_id, date_from, date_to))
        if user_id in self.failing_users:
            raise ZoomError(self.error_code, "anna@example.com is not allowed")
        return self.recordings.get(user_id, [])

    async def list_participants(self, meeting_uuid: str) -> list[ZoomParticipant]:
        self.participant_calls += 1
        if self.participants_error:
            raise ZoomError(self.participants_error)
        return self.participants.get(meeting_uuid, [])

    async def download(self, url: str, dest: Path) -> int:
        self.downloads += 1
        if self.download_error:
            raise ZoomError(self.download_error)
        _write(dest, self.content[url])
        return len(self.content[url])


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = False
        self.truncate = False

    async def upload_file(self, path: Path, key: str) -> None:
        if self.fail:
            raise RuntimeError("s3 unavailable")
        data = _read(path)
        self.objects[key] = data[:-1] if self.truncate else data

    async def size(self, key: str) -> int:
        return len(self.objects[key])


def _zoom_file(
    zoom: FakeZoom,
    file_id: str,
    content: bytes = b"video",
    *,
    file_type: str = "MP4",
    extension: str = "MP4",
    status: str = "completed",
    declared_size: int | None = None,
) -> ZoomRecordingFile:
    url = f"https://zoom.example/{file_id}"
    zoom.content[url] = content
    return ZoomRecordingFile(
        id=file_id,
        file_type=file_type,
        file_extension=extension,
        file_size=len(content) if declared_size is None else declared_size,
        download_url=url,
        status=status,
    )


def _meeting(files: list[ZoomRecordingFile], uuid: str = "uuid-1") -> ZoomMeetingRecording:
    return ZoomMeetingRecording(
        uuid=uuid,
        topic="Планёрка",
        start_time=datetime.fromisoformat("2026-12-10T09:00:00+00:00"),
        duration=45,
        recording_files=files,
    )


def _setup(tmp_path: Path) -> tuple[SyncRecordingsUseCase, FakeZoom, FakeStorage]:
    zoom = FakeZoom()
    zoom.recordings["u1"] = [
        _meeting(
            [
                _zoom_file(zoom, "f1"),
                _zoom_file(zoom, "f2", b"vtt", file_type="TRANSCRIPT", extension="VTT"),
            ]
        )
    ]
    zoom.participants["uuid-1"] = [
        ZoomParticipant(name="Анна Иванова", user_email="anna@example.com"),
        ZoomParticipant(name="Гость"),
    ]
    storage = FakeStorage()
    use_case = SyncRecordingsUseCase(zoom, storage, lookback_days=3, tmp_dir=tmp_path)  # type: ignore[arg-type]
    return use_case, zoom, storage


async def _files(session: AsyncSession) -> list[RecordingFile]:
    return list(await session.scalars(select(RecordingFile).order_by(RecordingFile.id)))


async def test_sync_stores_recording_files_and_participants(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, storage = _setup(tmp_path)

    assert await use_case.execute(session) is False

    recording = (await session.scalars(select(Recording))).one()
    assert (recording.source, recording.external_id, recording.topic) == (
        "zoom",
        "uuid-1",
        "Планёрка",
    )
    assert recording.started_at == datetime(2026, 12, 10, 9, 0)
    assert recording.duration_minutes == 45
    assert (recording.host_name, recording.host_email) == ("Анна Иванова", "anna@example.com")
    files = await _files(session)
    assert [f.status for f in files] == ["stored", "stored"]
    assert storage.objects == {
        f"recordings/2026/12/{recording.id}/{files[0].id}.mp4": b"video",
        f"recordings/2026/12/{recording.id}/{files[1].id}.vtt": b"vtt",
    }
    assert [f.storage_key for f in files] == list(storage.objects)
    people = (await session.scalars(select(RecordingParticipant))).all()
    assert sorted((p.name, p.email) for p in people) == [
        ("Анна Иванова", "anna@example.com"),
        ("Гость", None),
    ]
    assert _leftovers(tmp_path) == []
    today = utcnow().date()
    assert zoom.requested == [("u1", today - timedelta(days=3), today)]


async def test_second_sync_adds_nothing_and_downloads_nothing(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, _ = _setup(tmp_path)

    await use_case.execute(session)
    await use_case.execute(session)

    assert zoom.downloads == 2 and zoom.participant_calls == 1
    assert len((await session.scalars(select(Recording))).all()) == 1
    assert len(await _files(session)) == 2
    assert len((await session.scalars(select(RecordingParticipant))).all()) == 2


async def test_file_still_processing_is_picked_up_later(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, storage = _setup(tmp_path)
    video = _zoom_file(zoom, "f1")
    transcript = {"content": b"vtt", "file_type": "TRANSCRIPT", "extension": "VTT"}
    zoom.recordings["u1"] = [
        _meeting([video, _zoom_file(zoom, "f2", status="processing", **transcript)])
    ]

    await use_case.execute(session)
    assert [f.external_id for f in await _files(session)] == ["f1"]

    zoom.recordings["u1"] = [_meeting([video, _zoom_file(zoom, "f2", **transcript)])]
    await use_case.execute(session)

    assert [f.status for f in await _files(session)] == ["stored", "stored"]
    assert zoom.downloads == 2 and len(storage.objects) == 2


async def test_upload_failure_marks_file_failed_and_cleans_up(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, storage = _setup(tmp_path)
    storage.fail = True

    assert await use_case.execute(session) is False

    files = await _files(session)
    assert {f.status for f in files} == {"failed"}
    assert all(f.attempts == 1 and f.error == "s3 unavailable" for f in files)
    assert _leftovers(tmp_path) == []

    storage.fail = False
    await use_case.execute(session)  # пауза 15 минут ещё не прошла

    assert zoom.downloads == 2 and {f.status for f in files} == {"failed"}


async def test_failed_file_is_stored_once_retry_delay_has_passed(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, storage = _setup(tmp_path)
    storage.fail = True
    await use_case.execute(session)
    storage.fail = False
    files = await _files(session)
    for file in files:
        file.next_attempt_at = utcnow()
    await session.commit()

    await use_case.execute(session)

    assert [(f.status, f.error, f.attempts) for f in files] == [("stored", None, 1)] * 2
    assert zoom.downloads == 4 and len(storage.objects) == 2


async def test_truncated_download_is_not_marked_stored(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, storage = _setup(tmp_path)
    zoom.recordings["u1"] = [_meeting([_zoom_file(zoom, "f1", b"<ht", declared_size=5)])]

    await use_case.execute(session)

    (file,) = await _files(session)
    assert file.status == "failed" and storage.objects == {}
    assert file.error == "size mismatch: zoom=5, downloaded=3"
    assert _leftovers(tmp_path) == []


async def test_truncated_upload_is_not_marked_stored(session: AsyncSession, tmp_path: Path) -> None:
    use_case, _, storage = _setup(tmp_path)
    storage.truncate = True

    await use_case.execute(session)

    files = await _files(session)
    assert {f.status for f in files} == {"failed"}
    assert files[0].error == "size mismatch: downloaded=5, stored=4"
    assert files[0].storage_key is None


async def test_login_page_instead_of_file_marks_file_failed(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, storage = _setup(tmp_path)
    zoom.download_error = "download_not_authorized"

    await use_case.execute(session)

    files = await _files(session)
    assert [(f.status, f.error) for f in files] == [("failed", "download_not_authorized")] * 2
    assert storage.objects == {}


async def test_unknown_zoom_size_is_replaced_with_downloaded_size(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    zoom.recordings["u1"] = [_meeting([_zoom_file(zoom, "f1", declared_size=0)])]

    await use_case.execute(session)

    (file,) = await _files(session)
    assert (file.status, file.size_bytes) == ("stored", 5)


async def test_participants_failure_does_not_block_files(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    zoom.participants_error = "http_404"

    await use_case.execute(session)

    recording = (await session.scalars(select(Recording))).one()
    assert [f.status for f in await _files(session)] == ["stored", "stored"]
    assert recording.participants_synced_at is None

    zoom.participants_error = None
    await use_case.execute(session)

    assert recording.participants_synced_at is not None
    assert len((await session.scalars(select(RecordingParticipant))).all()) == 2


async def test_batch_limit_reports_remaining_files(session: AsyncSession, tmp_path: Path) -> None:
    use_case, zoom, storage = _setup(tmp_path)
    zoom.recordings["u1"] = [_meeting([_zoom_file(zoom, f"f{n}") for n in range(7)])]

    assert await use_case.execute(session) is True and len(storage.objects) == 5
    assert await use_case.execute(session) is False and len(storage.objects) == 7


async def test_one_failing_user_does_not_stop_the_rest(
    session: AsyncSession, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    zoom.users.insert(0, ZoomUser(id="u0", email="boris@example.com"))
    zoom.failing_users = {"u0"}

    await use_case.execute(session)

    recording = (await session.scalars(select(Recording))).one()
    assert recording.external_id == "uuid-1"
    assert [f.status for f in await _files(session)] == ["stored", "stored"]
    assert "u0" in caplog.text and "http_400" in caplog.text
    assert "example.com" not in caplog.text and "Планёрка" not in caplog.text


async def test_sync_fails_when_every_user_fails(session: AsyncSession, tmp_path: Path) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    zoom.failing_users = {"u1"}

    with pytest.raises(UseCaseError, match="http_400"):
        await use_case.execute(session)


async def test_sync_fails_when_users_cannot_be_listed(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    zoom.users_error = "authorization_failed"

    with pytest.raises(UseCaseError, match="authorization_failed"):
        await use_case.execute(session)


async def test_account_without_users_is_an_error(session: AsyncSession, tmp_path: Path) -> None:
    # У аккаунта Zoom всегда есть владелец: пустой список — признак сбоя, а не «записей нет».
    use_case, zoom, _ = _setup(tmp_path)
    zoom.users = []

    with pytest.raises(UseCaseError, match="no users"):
        await use_case.execute(session)


async def test_failed_batch_does_not_ask_for_an_immediate_rerun(
    session: AsyncSession, tmp_path: Path
) -> None:
    # Иначе при сломанном S3 worker без пауз перекачал бы весь архив Zoom впустую.
    use_case, zoom, storage = _setup(tmp_path)
    zoom.recordings["u1"] = [_meeting([_zoom_file(zoom, f"f{n}") for n in range(7)])]
    storage.fail = True

    assert await use_case.execute(session) is False
    assert zoom.downloads == 5


async def test_file_larger_than_free_disk_space_is_not_downloaded(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    monkeypatch.setattr(use_cases.shutil, "disk_usage", lambda _path: _DiskUsage(free=1 << 20))

    await use_case.execute(session)

    files = await _files(session)
    assert zoom.downloads == 0 and {f.status for f in files} == {"failed"}
    assert files[0].error is not None and files[0].error.startswith("not enough disk space")


async def test_temp_directory_is_private(session: AsyncSession, tmp_path: Path) -> None:
    use_case, zoom, storage = _setup(tmp_path)
    use_case = SyncRecordingsUseCase(zoom, storage, lookback_days=3, tmp_dir=tmp_path / "rec")  # type: ignore[arg-type]

    await use_case.execute(session)

    assert _mode(tmp_path / "rec") == 0o700


async def test_sync_catches_up_after_an_outage(session: AsyncSession, tmp_path: Path) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    today = utcnow().date()
    await _done_sync(session, days_ago=10)

    await use_case.execute(session)

    assert zoom.requested == [("u1", today - timedelta(days=10), today)]


async def test_catch_up_is_capped_at_thirty_days(
    session: AsyncSession, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    today = utcnow().date()
    await _done_sync(session, days_ago=90)

    await use_case.execute(session)

    assert zoom.requested == [("u1", today - timedelta(days=30), today)]
    assert "backfill_recordings" in caplog.text


async def test_recent_sync_keeps_the_usual_lookback(session: AsyncSession, tmp_path: Path) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    today = utcnow().date()
    await _done_sync(session, days_ago=0)

    await use_case.execute(session)

    assert zoom.requested == [("u1", today - timedelta(days=3), today)]


async def test_history_discovery_includes_deactivated_users(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    zoom.inactive_users = [ZoomUser(id="u9", first_name="Борис")]
    zoom.recordings["u9"] = [_meeting([_zoom_file(zoom, "f9")], uuid="uuid-9")]
    period = {"date_from": date(2024, 1, 1), "date_to": date(2026, 12, 14)}

    assert (await use_case.discover(session, **period)).recordings == 1
    result = await use_case.discover(session, **period, include_inactive=True)

    assert result == DiscoveryResult(recordings=2, failed_users=[])
    hosts = (await session.scalars(select(Recording.host_name).order_by(Recording.id))).all()
    assert hosts == ["Анна Иванова", "Борис"]


async def test_discover_registers_history_without_downloading(
    session: AsyncSession, tmp_path: Path
) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    period = {"date_from": date(2024, 1, 1), "date_to": date(2026, 12, 14)}

    result = await use_case.discover(session, **period)

    assert result == DiscoveryResult(recordings=1, failed_users=[])
    assert zoom.requested == [("u1", date(2024, 1, 1), date(2026, 12, 14))]
    assert zoom.downloads == 0
    assert [f.status for f in await _files(session)] == ["pending", "pending"]

    await use_case.discover(session, **period)

    assert len((await session.scalars(select(Recording))).all()) == 1
    assert len(await _files(session)) == 2


async def test_discover_reports_failed_users(session: AsyncSession, tmp_path: Path) -> None:
    use_case, zoom, _ = _setup(tmp_path)
    zoom.users.insert(0, ZoomUser(id="u0"))
    zoom.failing_users = {"u0"}
    zoom.error_code = "rate_limited"

    result = await use_case.discover(
        session, date_from=date(2024, 1, 1), date_to=date(2026, 12, 14)
    )

    assert result == DiscoveryResult(recordings=1, failed_users=["u0"])
