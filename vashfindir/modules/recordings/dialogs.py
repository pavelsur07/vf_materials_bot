from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from vashfindir.domain.recordings import RecordingFileStatus

RECORDING_FILE_STATUS_LABELS = {
    RecordingFileStatus.PENDING: "Ожидает",
    RecordingFileStatus.STORED: "Сохранён",
    RecordingFileStatus.FAILED: "Ошибка",
}

# Типы файлов Zoom; незнакомый тип показывается как есть.
RECORDING_FILE_TYPE_LABELS = {
    "MP4": "Видео",
    "M4A": "Аудио",
    "TRANSCRIPT": "Транскрипт",
    "CHAT": "Чат",
    "TIMELINE": "Таймлайн",
}

RECORDINGS_NOT_CONFIGURED_MESSAGE = (
    "Архив записей не настроен: заполните параметры Zoom и S3 в .env и перезапустите сервисы."
)

_MOSCOW = ZoneInfo("Europe/Moscow")


def format_moscow(value: datetime) -> str:
    """Наивный UTC из БД → «ДД.ММ.ГГГГ ЧЧ:ММ» по московскому времени."""
    return value.replace(tzinfo=UTC).astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M")


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} Б"
    value, unit = size_bytes / 1024, "КБ"
    if value >= 1024:
        value, unit = value / 1024, "МБ"
    if value >= 1024:
        value, unit = value / 1024, "ГБ"
    return f"{value:.1f} {unit}".replace(".", ",")
