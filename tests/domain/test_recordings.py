from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.db.models import Recording, RecordingFile, RecordingParticipant
from vashfindir.domain.jobs import complete_job, enqueue_job, utcnow
from vashfindir.domain.recordings import (
    RECORDINGS_SYNC_JOB,
    ParticipantData,
    count_files_by_status,
    get_recording,
    get_recording_file,
    last_sync_at,
    list_due_files,
    list_recordings,
    mark_file_failed,
    mark_file_stored,
    replace_participants,
    retry_delay,
    storage_key,
    upsert_recording,
    upsert_recording_file,
)


async def _recording(
    session: AsyncSession,
    external_id: str = "uuid-1",
    started_at: datetime = datetime(2026, 12, 10, 9, 0),
) -> Recording:
    return await upsert_recording(
        session,
        source="zoom",
        external_id=external_id,
        topic="Планёрка",
        started_at=started_at,
        duration_minutes=45,
        host_name="Анна Иванова",
        host_email="anna@example.com",
    )


async def _file(
    session: AsyncSession,
    recording: Recording,
    external_id: str = "f1",
    download_url: str = "https://zoom.example/f1",
) -> RecordingFile:
    return await upsert_recording_file(
        session,
        recording,
        external_id=external_id,
        file_type="MP4",
        file_extension="MP4",
        size_bytes=10,
        download_url=download_url,
    )


async def test_upsert_recording_is_idempotent(session: AsyncSession) -> None:
    first, second = await _recording(session), await _recording(session)

    assert first.id == second.id
    assert len((await session.scalars(select(Recording))).all()) == 1


async def test_upsert_file_does_not_reset_stored_file(session: AsyncSession) -> None:
    recording = await _recording(session)
    file = await _file(session, recording)
    assert (file.status, file.attempts) == ("pending", 0)

    refreshed = await _file(session, recording, download_url="https://zoom.example/f1-new")
    assert (refreshed.id, refreshed.download_url) == (file.id, "https://zoom.example/f1-new")

    await mark_file_stored(session, file, storage_key="k", size_bytes=10)
    again = await _file(session, recording, download_url="https://zoom.example/f1-newer")

    assert again.id == file.id
    assert (again.status, again.storage_key, again.stored_at is not None) == ("stored", "k", True)
    assert again.download_url == "https://zoom.example/f1-new"
    assert len((await session.scalars(select(RecordingFile))).all()) == 1


async def test_upsert_file_refreshes_expected_size_until_stored(session: AsyncSession) -> None:
    # Zoom может пересобрать файл (например, транскрипт): со старым размером
    # сверка падала бы на каждой попытке.
    recording = await _recording(session)
    file = await _file(session, recording)

    again = await upsert_recording_file(
        session,
        recording,
        external_id="f1",
        file_type="MP4",
        file_extension="MP4",
        size_bytes=12,
        download_url="https://zoom.example/f1",
    )
    assert (again.id, again.size_bytes) == (file.id, 12)

    await mark_file_stored(session, file, storage_key="k", size_bytes=12)
    await _file(session, recording)  # Zoom снова сообщает 10

    assert file.size_bytes == 12


async def test_last_sync_is_the_latest_completed_job(session: AsyncSession) -> None:
    assert await last_sync_at(session) is None
    old = await enqueue_job(session, RECORDINGS_SYNC_JOB, run_at=datetime(2026, 12, 1, 8, 0))
    new = await enqueue_job(session, RECORDINGS_SYNC_JOB, run_at=datetime(2026, 12, 5, 8, 0))
    await enqueue_job(
        session, RECORDINGS_SYNC_JOB, run_at=datetime(2026, 12, 9, 8, 0)
    )  # не выполнена
    other = await enqueue_job(session, "daily_stats", run_at=datetime(2026, 12, 12, 8, 0))
    for job in (old, new, other):
        await complete_job(session, job)

    assert await last_sync_at(session) == datetime(2026, 12, 5, 8, 0)


async def test_failed_file_is_due_only_after_retry_delay(session: AsyncSession) -> None:
    file = await _file(session, await _recording(session))
    now = utcnow()
    assert [f.id for f in await list_due_files(session, now=now, limit=10)] == [file.id]

    await mark_file_failed(session, file, "boom", now=now)

    assert (file.status, file.attempts, file.error) == ("failed", 1, "boom")
    assert file.next_attempt_at == now + timedelta(minutes=15)
    assert await list_due_files(session, now=now, limit=10) == []
    later = now + timedelta(minutes=15)
    assert [f.id for f in await list_due_files(session, now=later, limit=10)] == [file.id]


async def test_stored_file_clears_error_and_keeps_real_size(session: AsyncSession) -> None:
    file = await _file(session, await _recording(session))
    await mark_file_failed(session, file, "x" * 5000, now=utcnow())
    assert file.error is not None and len(file.error) == 4000

    await mark_file_stored(session, file, storage_key="k", size_bytes=7)

    assert (file.status, file.error, file.size_bytes, file.storage_key) == ("stored", None, 7, "k")


async def test_due_files_respect_limit_and_skip_stored(session: AsyncSession) -> None:
    recording = await _recording(session)
    first = await _file(session, recording, "f1")
    second = await _file(session, recording, "f2")
    await _file(session, recording, "f3")
    await mark_file_stored(session, first, storage_key="k", size_bytes=10)

    due = await list_due_files(session, now=utcnow(), limit=1)

    assert [f.id for f in due] == [second.id]


async def test_list_recordings_pages_newest_first_and_counts_statuses(
    session: AsyncSession,
) -> None:
    assert await count_files_by_status(session) == {"pending": 0, "stored": 0, "failed": 0}
    files = []
    for day in (10, 11, 12):
        recording = await _recording(session, f"uuid-{day}", datetime(2026, 12, day, 9, 0))
        files.append(await _file(session, recording))
    await mark_file_stored(session, files[0], storage_key="k", size_bytes=10)
    await mark_file_failed(session, files[1], "boom", now=utcnow())

    assert [r.started_at.day for r in await list_recordings(session, limit=2)] == [12, 11]
    assert [r.started_at.day for r in await list_recordings(session, limit=2, offset=2)] == [10]
    assert await count_files_by_status(session) == {"pending": 1, "stored": 1, "failed": 1}


async def test_get_recording_and_file_return_none_for_unknown_ids(session: AsyncSession) -> None:
    recording = await _recording(session)
    file = await _file(session, recording)

    assert (await get_recording(session, recording.id)) is recording
    assert (await get_recording_file(session, file.id)) is file
    assert await get_recording(session, 9999) is None
    assert await get_recording_file(session, 9999) is None


def test_retry_delay_doubles_and_never_exceeds_a_day() -> None:
    assert [retry_delay(n) for n in (1, 2, 3)] == [
        timedelta(minutes=15),
        timedelta(minutes=30),
        timedelta(hours=1),
    ]
    assert retry_delay(8) == retry_delay(1000) == timedelta(hours=24)


async def test_storage_key_contains_only_ids(session: AsyncSession) -> None:
    recording = await _recording(session)
    file = await _file(session, recording)

    assert storage_key(recording, file) == f"recordings/2026/12/{recording.id}/{file.id}.mp4"
    file.file_extension = "../x"
    assert storage_key(recording, file) == f"recordings/2026/12/{recording.id}/{file.id}.bin"


async def test_replace_participants_collapses_rejoins_and_blank_names(
    session: AsyncSession,
) -> None:
    recording = await _recording(session)
    assert recording.participants_synced_at is None

    await replace_participants(
        session,
        recording,
        [
            ParticipantData(name="Анна", email="anna@example.com"),
            ParticipantData(name="Анна (iPhone)", email="ANNA@example.com"),
            ParticipantData(name="Гость"),
            ParticipantData(name="гость"),
            ParticipantData(name=" "),
        ],
    )

    query = select(RecordingParticipant).order_by(RecordingParticipant.id)
    rows = (await session.scalars(query)).all()
    assert [(p.name, p.email) for p in rows] == [("Анна", "anna@example.com"), ("Гость", None)]
    assert recording.participants_synced_at is not None

    await replace_participants(session, recording, [ParticipantData(name="Пётр")])

    rows = (await session.scalars(query)).all()
    assert [(p.name, p.email) for p in rows] == [("Пётр", None)]
