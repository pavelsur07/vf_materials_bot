import logging
import sys
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.apps.worker import backfill_recordings
from vashfindir.apps.worker.backfill_recordings import backfill, main
from vashfindir.core.config import Settings
from vashfindir.core.exceptions import UseCaseError
from vashfindir.domain.jobs import utcnow
from vashfindir.modules.recordings.dto import DiscoveryResult


def _use_case(result: DiscoveryResult | Exception) -> MagicMock:
    use_case = MagicMock()
    use_case.discover = AsyncMock(side_effect=[result])
    return use_case


async def test_backfill_discovers_from_given_date_until_today(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    use_case = _use_case(DiscoveryResult(recordings=3, failed_users=[]))

    assert await backfill(use_case, session, date(2024, 1, 1)) == 0

    use_case.discover.assert_awaited_once_with(
        session, date_from=date(2024, 1, 1), date_to=utcnow().date(), include_inactive=True
    )
    assert "3" in caplog.text


async def test_backfill_names_failed_users_and_exits_nonzero(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    use_case = _use_case(DiscoveryResult(recordings=3, failed_users=["u0"]))

    assert await backfill(use_case, session, date(2024, 1, 1)) == 1

    assert "u0" in caplog.text


async def test_backfill_reports_zoom_failure_and_exits_nonzero(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    use_case = _use_case(UseCaseError("zoom: authorization_failed: Invalid client_id"))

    assert await backfill(use_case, session, date(2024, 1, 1)) == 1

    assert "authorization_failed" in caplog.text


@pytest.mark.parametrize("argv", [[], ["не-дата"], ["2999-01-01"]])
def test_main_rejects_missing_invalid_or_future_date(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["backfill_recordings", *argv])

    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code not in (0, None)


def test_main_requires_zoom_and_s3_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["backfill_recordings", "2024-01-01"])
    monkeypatch.setattr(backfill_recordings, "get_settings", lambda: Settings.model_validate({}))

    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code == "Параметры Zoom и S3 не заданы в .env."
