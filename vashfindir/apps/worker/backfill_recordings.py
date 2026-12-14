"""Разовая загрузка истории записей Zoom.

Запуск: python -m vashfindir.apps.worker.backfill_recordings <ГГГГ-ММ-ДД>

Команда только заводит карточки записей и файлов с указанной даты; сами файлы
переносит worker обычным порядком. Повторный запуск безопасен: дубликатов не будет.
"""

import argparse
import asyncio
import logging
from datetime import date

from aiohttp import ClientSession
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.apps.worker.handlers import build_recordings_use_case
from vashfindir.core.config import Settings, get_settings
from vashfindir.core.exceptions import UseCaseError
from vashfindir.db.session import create_engine, create_session_factory
from vashfindir.domain.jobs import utcnow
from vashfindir.modules.recordings.use_cases import SyncRecordingsUseCase

logger = logging.getLogger(__name__)


async def backfill(use_case: SyncRecordingsUseCase, session: AsyncSession, date_from: date) -> int:
    """Завести карточки с date_from до сегодня; вернуть код завершения процесса."""
    try:
        # С деактивированными пользователями: записи бывших сотрудников тоже в облаке Zoom.
        result = await use_case.discover(
            session, date_from=date_from, date_to=utcnow().date(), include_inactive=True
        )
    except UseCaseError as error:
        logger.error("Загрузка истории не выполнена: %s", error)
        return 1
    logger.info(
        "Найдено встреч с записями: %s. Файлы перенесёт worker, ход виден в /admin/recordings.",
        result.recordings,
    )
    if result.failed_users:
        # Пропуск не должен остаться незамеченным: записи этих пользователей не заведены.
        logger.error(
            "Zoom вернул ошибку по пользователям: %s. Запустите команду ещё раз.",
            ", ".join(result.failed_users),
        )
        return 1
    return 0


def _start_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("нужна дата в формате ГГГГ-ММ-ДД") from None
    if parsed > utcnow().date():
        raise argparse.ArgumentTypeError("дата не может быть в будущем")
    return parsed


async def _run(settings: Settings, date_from: date) -> int:
    engine = create_engine()
    try:
        async with ClientSession() as http_session, create_session_factory(engine)() as session:
            use_case = build_recordings_use_case(settings, http_session)
            return await backfill(use_case, session, date_from)
    finally:
        # Без этого незакрытое соединение aiosqlite может не дать процессу завершиться.
        await engine.dispose()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    parser = argparse.ArgumentParser(
        prog="python -m vashfindir.apps.worker.backfill_recordings",
        description="Завести карточки записей Zoom с указанной даты; файлы перенесёт worker.",
    )
    parser.add_argument(
        "date_from", type=_start_date, metavar="ГГГГ-ММ-ДД", help="с какой даты искать записи"
    )
    args = parser.parse_args()
    settings = get_settings()
    if not settings.recordings_configured:
        raise SystemExit("Параметры Zoom и S3 не заданы в .env.")
    raise SystemExit(asyncio.run(_run(settings, args.date_from)))


if __name__ == "__main__":
    main()
