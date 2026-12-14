from datetime import datetime

import pytest
from sqlalchemy.exc import IntegrityError

from vashfindir.core.config import Settings
from vashfindir.db import session as db_session
from vashfindir.db.models import Base, Recording


async def test_database_errors_do_not_expose_row_values(monkeypatch: pytest.MonkeyPatch) -> None:
    # Текст ошибки БД уходит в логи, jobs.last_error и GlitchTip, а в строках — персональные данные.
    monkeypatch.setattr(
        db_session,
        "get_settings",
        lambda: Settings.model_validate({"database_url": "sqlite+aiosqlite:///:memory:"}),
    )
    engine = db_session.create_engine()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with db_session.create_session_factory(engine)() as session:
            for _ in range(2):
                session.add(
                    Recording(
                        source="zoom",
                        external_id="uuid-1",
                        topic="Секретная тема",
                        started_at=datetime(2026, 12, 10, 9, 0),
                        host_name="Анна Иванова",
                        host_email="anna@example.com",
                    )
                )
            with pytest.raises(IntegrityError) as error:
                await session.flush()
    finally:
        await engine.dispose()

    text = str(error.value)
    assert "uq_recording_source_external" in text or "UNIQUE" in text
    for private in ("Секретная тема", "Анна Иванова", "anna@example.com"):
        assert private not in text
