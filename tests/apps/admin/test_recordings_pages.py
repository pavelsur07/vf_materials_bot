import logging
import re
from collections.abc import AsyncIterator, Generator
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from vashfindir.apps.admin.app import create_admin_app
from vashfindir.apps.admin.auth import hash_password
from vashfindir.core.config import Settings
from vashfindir.db.models import Base
from vashfindir.domain.jobs import utcnow
from vashfindir.domain.recordings import (
    ParticipantData,
    mark_file_failed,
    mark_file_stored,
    replace_participants,
    upsert_recording,
    upsert_recording_file,
)

ADMIN_PASSWORD = "admin-pass"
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
STORED_KEY = "recordings/2026/12/1/1.mp4"
FAILED_ERROR = "size mismatch: zoom=5, downloaded=3"


class FakeStorage:
    def presigned_url(self, key: str, *, expires_in: int) -> str:
        return f"https://s3.example/{key}?ttl={expires_in}"


@dataclass(frozen=True)
class Seeded:
    recording_id: int
    stored_file_id: int
    failed_file_id: int


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest_asyncio.fixture
async def seeded(session_factory: async_sessionmaker[AsyncSession]) -> Seeded:
    async with session_factory() as session:
        recording = await upsert_recording(
            session,
            source="zoom",
            external_id="uuid-1",
            topic="Планёрка",
            started_at=datetime(2026, 12, 10, 9, 0),
            duration_minutes=45,
            host_name="Анна Иванова",
            host_email="anna@example.com",
        )
        await replace_participants(
            session,
            recording,
            [
                ParticipantData(name="Анна Иванова", email="anna@example.com"),
                ParticipantData(name="Гость"),
            ],
        )
        video = await upsert_recording_file(
            session,
            recording,
            external_id="f1",
            file_type="MP4",
            file_extension="MP4",
            size_bytes=350 * 1024**2,
            download_url="https://zoom.example/f1",
        )
        transcript = await upsert_recording_file(
            session,
            recording,
            external_id="f2",
            file_type="TRANSCRIPT",
            file_extension="VTT",
            size_bytes=5,
            download_url="https://zoom.example/f2",
        )
        await mark_file_stored(session, video, storage_key=STORED_KEY, size_bytes=350 * 1024**2)
        await mark_file_failed(session, transcript, FAILED_ERROR, now=utcnow())
        return Seeded(recording.id, video.id, transcript.id)


@pytest_asyncio.fixture
async def many(session_factory: async_sessionmaker[AsyncSession], seeded: Seeded) -> None:
    async with session_factory() as session:
        for number in range(101):
            await upsert_recording(
                session,
                source="zoom",
                external_id=f"old-{number}",
                topic="",
                started_at=datetime(2026, 11, 1, 9, 0) - timedelta(days=number),
                duration_minutes=30,
                host_name=None,
                host_email=None,
            )
        await session.commit()


def _client(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    configured: bool = True,
    storage: FakeStorage | None = None,
) -> TestClient:
    settings = Settings.model_validate(
        {
            "admin_secret_key": "test-secret-key",
            "admin_username": "admin",
            "admin_password_hash": hash_password(ADMIN_PASSWORD),
            **(RECORDINGS if configured else {}),
        }
    )
    app = create_admin_app(settings, session_factory, recordings_storage=storage)  # type: ignore[arg-type]
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def client(session_factory: async_sessionmaker[AsyncSession]) -> Generator[TestClient, None, None]:
    with _client(session_factory, storage=FakeStorage()) as test_client:
        yield test_client


def _login(client: TestClient) -> None:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/admin/login").text)
    assert match is not None
    response = client.post(
        "/admin/login",
        data={"username": "admin", "password": ADMIN_PASSWORD, "csrf_token": match.group(1)},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_recordings_require_auth(client: TestClient, seeded: Seeded) -> None:
    for path in (
        "/admin/recordings",
        f"/admin/recordings/{seeded.recording_id}",
        f"/admin/recordings/files/{seeded.stored_file_id}/open",
    ):
        response = client.get(path, follow_redirects=False)

        assert (response.status_code, response.headers["location"]) == (303, "/admin/login")


def test_list_shows_when_who_and_progress(client: TestClient, seeded: Seeded) -> None:
    _login(client)

    text = client.get("/admin/recordings").text

    for expected in ("10.12.2026 12:00", "Планёрка", "Анна Иванова", "Гость", "45 мин", "1 из 2"):
        assert expected in text
    assert f'href="/admin/recordings/{seeded.recording_id}"' in text
    assert re.search(r'href="/admin/recordings"[^>]* aria-current="page"', text)
    assert "anna@example.com" not in text


def test_empty_list_has_placeholder(client: TestClient) -> None:
    _login(client)

    text = client.get("/admin/recordings").text

    assert "Пока нет записей." in text
    assert "Сохранено: 0" in text and "?page=" not in text


def test_list_is_paged_and_shows_file_counters(
    client: TestClient, seeded: Seeded, many: None
) -> None:
    _login(client)

    first = client.get("/admin/recordings").text

    assert 'href="/admin/recordings?page=2"' in first
    assert 'href="/admin/recordings?page=1"' not in first
    assert "Сохранено: 1" in first and "Ожидает: 0" in first and "Ошибок: 1" in first
    assert first.count('href="/admin/recordings/') == 100
    assert "Без темы" in first

    second = client.get("/admin/recordings?page=2").text

    assert 'href="/admin/recordings?page=1"' in second
    assert 'href="/admin/recordings?page=3"' not in second
    assert second.count('href="/admin/recordings/') == 2
    for bad in ("abc", "0", "-1", "²"):
        assert 'href="/admin/recordings?page=2"' in client.get(f"/admin/recordings?page={bad}").text


def test_detail_lists_participants_and_files(client: TestClient, seeded: Seeded) -> None:
    _login(client)

    text = client.get(f"/admin/recordings/{seeded.recording_id}").text

    for expected in (
        "Планёрка",
        "10.12.2026 12:00",
        "Анна Иванова",
        "Гость",
        "Видео",
        "350,0 МБ",
        "Сохранён",
        "Транскрипт",
        "Ошибка",
        FAILED_ERROR,
        "← Все записи",
    ):
        assert expected in text
    assert f'href="/admin/recordings/files/{seeded.stored_file_id}/open"' in text
    assert f'href="/admin/recordings/files/{seeded.failed_file_id}/open"' not in text
    assert re.search(r'href="/admin/recordings"[^>]* aria-current="page"', text)


def test_open_redirects_to_ten_minute_link(
    client: TestClient, seeded: Seeded, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    _login(client)

    response = client.get(
        f"/admin/recordings/files/{seeded.stored_file_id}/open", follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"https://s3.example/{STORED_KEY}?ttl=600"
    assert f"Recording file {seeded.stored_file_id} opened by admin" in caplog.text


def test_open_returns_404_for_unstored_unknown_or_unconfigured(
    client: TestClient, session_factory: async_sessionmaker[AsyncSession], seeded: Seeded
) -> None:
    _login(client)

    assert client.get(f"/admin/recordings/files/{seeded.failed_file_id}/open").status_code == 404
    assert client.get("/admin/recordings/files/9999/open").status_code == 404
    assert client.get("/admin/recordings/9999").status_code == 404

    with _client(session_factory, storage=None) as client_without_storage:
        _login(client_without_storage)
        response = client_without_storage.get(
            f"/admin/recordings/files/{seeded.stored_file_id}/open", follow_redirects=False
        )
        assert response.status_code == 404


def test_menu_item_is_hidden_until_configured(
    client: TestClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    _login(client)
    assert 'href="/admin/recordings"' in client.get("/admin/").text

    with _client(session_factory, configured=False) as client_without_settings:
        _login(client_without_settings)

        assert 'href="/admin/recordings"' not in client_without_settings.get("/admin/").text
        page = client_without_settings.get("/admin/recordings").text
        assert "Архив записей не настроен" in page
