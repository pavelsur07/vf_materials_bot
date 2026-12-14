# Архив записей созвонов Zoom → S3: план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Цель:** облачные записи Zoom автоматически переносятся в S3, у каждой есть карточка в БД (когда, кто, тема, файлы), файл открывается из админки по временной ссылке.

**Архитектура:** периодическая задача `recordings_sync` в существующем worker опрашивает Zoom, заводит карточки и переносит до 5 файлов за запуск через временный файл на диске. Адаптеры Zoom и S3 лежат в `integrations/`, операции с данными в `domain/recordings.py`, сценарий в `modules/recordings/`, страницы в существующей админке. Историю загружает разовая команда: она заводит карточки с указанной даты, а файлы переносит тот же worker. Нового процесса, вебхука и правок nginx нет.

**Стек:** Python 3.12+, aiohttp (Zoom), boto3 через `asyncio.to_thread` (S3), SQLAlchemy 2 async + Alembic, FastAPI + Jinja2 + Tabler, pytest.

**Спецификация:** `docs/superpowers/specs/2026-12-14-recordings-zoom-design.md`

## Перед началом

- В рабочем каталоге на `master` лежит незакоммиченная работа (атрибуция, Tabler-шаблоны, миграции `9279e50425d2` и `d57c9002f78a`). План опирается на неё: head миграций `d57c9002f78a`, меню в `templates/layouts/app.html`. Сначала её нужно закоммитить, затем создать ветку `feature/recordings-zoom`.
- Базовое состояние: `uv run pytest` — 223 теста проходят.

## Global Constraints

- Единственная новая зависимость: `boto3>=1.36`. Блокирующие вызовы boto3 и запись на диск — только через `asyncio.to_thread`.
- Слои: `integrations/` не импортирует `domain/` и `modules/`; aiogram и fastapi — только в `apps/`.
- Настройки только в `vashfindir/core/config.py`, секреты типа `SecretStr`. В логи не попадают токены, ключи, имена и email участников, темы встреч.
- Схема БД только через `uv run alembic revision --autogenerate`; текущий head — `d57c9002f78a`.
- Время в БД — наивный UTC, как в `vashfindir.domain.jobs.utcnow`.
- Точные значения: тип задачи `recordings_sync`; интервал 15 минут; до 5 файлов за запуск; статусы файла `pending`, `stored`, `failed`; пауза между попытками `15 мин × 2^(попытки−1)`, не больше 24 часов, число попыток не ограничено; срок временной ссылки 600 секунд; ключ объекта `recordings/<ГГГГ>/<ММ>/<id записи>/<id файла>.<расширение>`; `source` = `zoom`.
- Zoom отдаёт записи пользователя не больше чем за месяц: один запрос покрывает окно не длиннее 28 дней. Команда загрузки истории: `python -m vashfindir.apps.worker.backfill_recordings <ГГГГ-ММ-ДД>`. Список в админке — по 100 записей на страницу.
- Scopes приложения Zoom: `user:read:list_users:admin`, `cloud_recording:read:list_user_recordings:admin`, `meeting:read:list_past_participants:admin`.
- Перед каждым коммитом зелёные: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy vashfindir/`, `uv run pytest`.
- Сообщения коммитов — на русском, в повелительном наклонении, один коммит на задачу.

## Review Focus

Условия, о которых спецификация молчит, но с которыми модуль столкнётся. Тест на каждое добавлен в задачу-владельца.

1. Zoom отдаёт HTML-страницу входа с кодом 200 вместо файла (нет прав или истёк токен) — файл получает `failed`, а не `stored`. Задачи 3 и 5.
2. Один пользователь Zoom без прав на облачную запись возвращает ошибку на запрос списка — записи остальных пользователей всё равно переносятся; если ошибку вернули все, задача падает. Задача 5.
3. При загрузке истории Zoom возвращает ошибку по одному пользователю (например, лимит запросов) — команда называет его и завершается с ненулевым кодом, а не пропускает молча. Задачи 5 и 7.
4. Участник несколько раз переподключался, у гостя нет email, имя пустое — одна строка на человека, без падения. Задача 2.
5. При первом опросе часть файлов встречи ещё обрабатывается в Zoom — они добавляются при следующем опросе, уже сохранённые не скачиваются повторно. Задача 5.

---

### Task 0: Проверка Zoom и S3 на реальных аккаунтах (вручную, без кода)

Выполняет владелец аккаунтов. Если ожидание не выполняется — остановиться и сообщить, не начиная задачу 3.

- [ ] **Шаг 1.** В Zoom App Marketplace создать приложение Server-to-Server OAuth, выдать три scope из Global Constraints, активировать. Записать Account ID, Client ID, Client Secret.

- [ ] **Шаг 2.** Получить токен:

```bash
curl -s -u "$ZOOM_CLIENT_ID:$ZOOM_CLIENT_SECRET" -X POST \
  "https://zoom.us/oauth/token?grant_type=account_credentials&account_id=$ZOOM_ACCOUNT_ID"
```

Ожидание: JSON с `access_token` и `expires_in: 3600`; в `scope` перечислены все три scope.

- [ ] **Шаг 3.** Проверить три запроса (`$UUID_ENC` — uuid встречи, URL-кодированный; если начинается с `/` или содержит `//` — кодированный дважды):

```bash
curl -s -H "Authorization: Bearer $TOKEN" "https://api.zoom.us/v2/users?status=active&page_size=300"
curl -s -H "Authorization: Bearer $TOKEN" "https://api.zoom.us/v2/users/$USER_ID/recordings?from=2026-11-15&to=2026-12-14&page_size=300"
curl -s -H "Authorization: Bearer $TOKEN" "https://api.zoom.us/v2/past_meetings/$UUID_ENC/participants?page_size=300"
```

Ожидание: `users[]` с `id`, `email`, `first_name`, `last_name`; `meetings[]` с `uuid`, `topic`, `start_time`, `duration`, `recording_files[]` (`id`, `file_type`, `file_extension`, `file_size`, `download_url`, `status`); `participants[]` с `name`, `user_email`.

- [ ] **Шаг 3а.** Повторить второй запрос для самого старого месяца, за который в Zoom есть записи, и третий — для самой старой встречи. Ожидание: встречи возвращаются. Записать: отдаёт ли Zoom участников старой встречи (если нет, у исторических записей в карточке будет только организатор); дату самой старой записи (аргумент команды в задаче 9); общий объём облачного хранилища Zoom из настроек записей аккаунта (столько переедет в S3).

- [ ] **Шаг 3б.** Добавлено по итогам проверки кода. Проверить и записать: (1) второй запрос для деактивированного пользователя (`/users?status=inactive`) возвращает его встречи, а не ошибку — иначе команда истории будет каждый раз называть таких пользователей и выходить с кодом 1; (2) встреча, записанная сегодня, есть в ответе с `to` = сегодня; (3) после получения второго токена запрос с первым токеном по-прежнему проходит.

- [ ] **Шаг 4.** Сверить размер для одного видео и одного транскрипта:

```bash
curl -s -o /dev/null -w '%{http_code} %{size_download} %{redirect_url}\n' \
  -H "Authorization: Bearer $TOKEN" "$DOWNLOAD_URL"
```

При `302` повторить ту же команду для `redirect_url` уже без заголовка. Ожидание: `size_download` равен `file_size` из шага 3 для обоих типов. Если для транскрипта не равен — сообщить: в задаче 5 сверку с `file_size` нужно будет ограничить типами `MP4` и `M4A`.

- [ ] **Шаг 5.** Создать приватный бакет в S3-совместимом хранилище и ключ доступа с правом чтения и записи только в него. Записать endpoint, регион, имя бакета, ключ.

---

### Task 1: Настройки и зависимость boto3

**Файлы:**
- Изменить: `pyproject.toml`, `uv.lock`, `vashfindir/core/config.py`, `.env.example`, `.gitignore`, `AGENTS.md`
- Тест: `tests/core/test_config.py`

**Интерфейсы:**
- Производит: поля `Settings`: `zoom_account_id: str`, `zoom_client_id: str`, `zoom_client_secret: SecretStr`, `s3_endpoint_url: str`, `s3_region: str`, `s3_bucket: str`, `s3_access_key_id: str`, `s3_secret_access_key: SecretStr`, `recordings_sync_lookback_days: int` (по умолчанию 3, от 1 до 30), `recordings_tmp_dir: str` (по умолчанию `./data/tmp/recordings`); свойство `recordings_configured: bool`.

- [ ] **Шаг 1: написать падающие тесты** в `tests/core/test_config.py`

```python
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


def test_recordings_configured_requires_every_zoom_and_s3_field() -> None:
    assert Settings.model_validate(RECORDINGS).recordings_configured is True
    assert Settings.model_validate({}).recordings_configured is False
    for name in RECORDINGS:
        assert Settings.model_validate({**RECORDINGS, name: " "}).recordings_configured is False


def test_recordings_sync_lookback_defaults_and_bounds() -> None:
    assert Settings.model_validate({}).recordings_sync_lookback_days == 3
    for bad in (0, 31):
        with pytest.raises(ValidationError):
            Settings.model_validate({"recordings_sync_lookback_days": bad})
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/core/test_config.py -q` → ошибки `AttributeError: recordings_configured`.

- [ ] **Шаг 3: реализовать.**
  - `uv add "boto3>=1.36"`.
  - В `pyproject.toml` в существующий список `ignore_missing_imports` добавить `"boto3.*"` и `"botocore.*"`.
  - В `Settings` добавить поля из блока «Интерфейсы» одним блоком с комментарием «Архив записей созвонов: Zoom → S3» и свойство `recordings_configured` (все восемь значений Zoom и S3 непустые после `strip()`).
  - В `.env.example` добавить блок с десятью переменными без значений (`RECORDINGS_SYNC_LOOKBACK_DAYS=3`, `RECORDINGS_TMP_DIR=./data/tmp/recordings`) и комментарием, что модуль включается, когда заполнены все параметры Zoom и S3.
  - В `.gitignore` добавить `data/tmp/`.
  - В `AGENTS.md`, раздел «Стек»: `- boto3 — клиент S3-совместимого хранилища для архива записей созвонов; вызовы только через asyncio.to_thread.`

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/core/test_config.py -q` → все зелёные.

- [ ] **Шаг 5: коммит.** `git add pyproject.toml uv.lock vashfindir/core/config.py .env.example .gitignore AGENTS.md tests/core/test_config.py && git commit -m "Добавить настройки Zoom и S3 для архива записей"`

---

### Task 2: Данные — модели, миграция, `domain/recordings.py`

**Файлы:**
- Создать: `vashfindir/domain/recordings.py`, `vashfindir/db/migrations/versions/<revision>_recordings_archive.py` (автогенерация)
- Изменить: `vashfindir/db/models.py`
- Тест: `tests/domain/test_recordings.py`

**Интерфейсы:**
- Производит модели в `vashfindir/db/models.py`:
  - `Recording` (`recordings`): `id`, `source: String(16)`, `external_id: String(128)`, `topic: String(255)`, `started_at: DateTime` (индекс), `duration_minutes: int`, `host_name: str | None`, `host_email: str | None`, `participants_synced_at: datetime | None`, `created_at`; `UniqueConstraint("source", "external_id", name="uq_recording_source_external")`; `files` и `participants` — `relationship(lazy="selectin")`, порядок по `RecordingFile.id` и `RecordingParticipant.name`.
  - `RecordingFile` (`recording_files`): `id`, `recording_id` (FK, индекс), `external_id: String(128)`, `file_type: String(32)`, `file_extension: String(8)`, `size_bytes: BigInteger` (0 по умолчанию), `download_url: Text`, `status: String(8)` (`pending` по умолчанию), `attempts: int` (0), `next_attempt_at: DateTime`, `error: Text | None`, `storage_key: Text | None`, `stored_at: datetime | None`, `created_at`; `UniqueConstraint("recording_id", "external_id", name="uq_recording_file_external")`, `CheckConstraint("status IN ('pending', 'stored', 'failed')", name="ck_recording_file_status")`, `Index("ix_recording_files_due", "status", "next_attempt_at")`.
  - `RecordingParticipant` (`recording_participants`): `id`, `recording_id` (FK, индекс), `name: String(255)`, `email: String(255) | None`.
- Производит в `vashfindir/domain/recordings.py`:

```python
RECORDINGS_SYNC_JOB = "recordings_sync"
RECORDINGS_SYNC_INTERVAL = timedelta(minutes=15)
SYNC_BATCH_FILES = 5

class RecordingFileStatus(StrEnum): PENDING = "pending"; STORED = "stored"; FAILED = "failed"
class ParticipantData(BaseModel):  # frozen
    name: str = ""
    email: str | None = None

async def upsert_recording(session, *, source: str, external_id: str, topic: str, started_at: datetime,
                           duration_minutes: int, host_name: str | None, host_email: str | None) -> Recording
async def upsert_recording_file(session, recording: Recording, *, external_id: str, file_type: str,
                                file_extension: str, size_bytes: int, download_url: str) -> RecordingFile
async def replace_participants(session, recording: Recording, people: Sequence[ParticipantData]) -> None
async def list_due_files(session, *, now: datetime, limit: int) -> list[RecordingFile]
async def mark_file_stored(session, file: RecordingFile, *, storage_key: str, size_bytes: int) -> None
async def mark_file_failed(session, file: RecordingFile, error: str, *, now: datetime) -> None
async def get_recording(session, recording_id: int) -> Recording | None
async def get_recording_file(session, file_id: int) -> RecordingFile | None
async def list_recordings(session, *, limit: int = 100, offset: int = 0) -> list[Recording]  # новые сверху
async def count_files_by_status(session) -> dict[str, int]
def retry_delay(attempts: int) -> timedelta
def storage_key(recording: Recording, file: RecordingFile) -> str
```

- [ ] **Шаг 1: написать падающие тесты** в `tests/domain/test_recordings.py` (фикстура `session` из `tests/conftest.py`; вспомогательные `_recording(session)` — запись `source="zoom"`, `external_id="uuid-1"`, `topic="Планёрка"`, `started_at=datetime(2026, 12, 10, 9, 0)`, 45 минут, организатор «Анна Иванова», `anna@example.com`; `_file(session, recording, external_id="f1")` — `MP4`, расширение `MP4`, 10 байт)

```python
async def test_upsert_recording_is_idempotent(session):
    first, second = await _recording(session), await _recording(session)
    assert first.id == second.id
    assert len((await session.scalars(select(Recording))).all()) == 1

async def test_upsert_file_does_not_reset_stored_file(session):
    file = await _file(session, recording)
    assert (file.status, file.attempts) == ("pending", 0)
    await mark_file_stored(session, file, storage_key="k", size_bytes=10)
    again = await _file(session, recording)          # тот же external_id, новый download_url
    assert again.id == file.id
    assert (again.status, again.storage_key, again.stored_at is not None) == ("stored", "k", True)

async def test_failed_file_is_due_only_after_retry_delay(session):
    now = utcnow()
    assert [f.id for f in await list_due_files(session, now=now, limit=10)] == [file.id]
    await mark_file_failed(session, file, "boom", now=now)
    assert (file.status, file.attempts, file.error) == ("failed", 1, "boom")
    assert file.next_attempt_at == now + timedelta(minutes=15)
    assert await list_due_files(session, now=now, limit=10) == []
    later = now + timedelta(minutes=15)
    assert [f.id for f in await list_due_files(session, now=later, limit=10)] == [file.id]

async def test_due_files_respect_limit_and_skip_stored(session):
    # три файла, первый сохранён → limit=1 возвращает второй

async def test_list_recordings_pages_newest_first_and_counts_statuses(session):
    # три записи с началом 10, 11 и 12 декабря; по одному файлу: stored, failed, pending
    assert [r.started_at.day for r in await list_recordings(session, limit=2)] == [12, 11]
    assert [r.started_at.day for r in await list_recordings(session, limit=2, offset=2)] == [10]
    assert await count_files_by_status(session) == {"pending": 1, "stored": 1, "failed": 1}

def test_retry_delay_doubles_and_never_exceeds_a_day():
    assert [retry_delay(n) for n in (1, 2, 3)] == [
        timedelta(minutes=15), timedelta(minutes=30), timedelta(hours=1)]
    assert retry_delay(8) == retry_delay(1000) == timedelta(hours=24)

async def test_storage_key_contains_only_ids(session):
    assert storage_key(recording, file) == f"recordings/2026/12/{recording.id}/{file.id}.mp4"
    file.file_extension = "../x"
    assert storage_key(recording, file) == f"recordings/2026/12/{recording.id}/{file.id}.bin"

async def test_replace_participants_collapses_rejoins_and_blank_names(session):
    await replace_participants(session, recording, [
        ParticipantData(name="Анна", email="anna@example.com"),
        ParticipantData(name="Анна (iPhone)", email="ANNA@example.com"),
        ParticipantData(name="Гость"), ParticipantData(name="гость"), ParticipantData(name=" "),
    ])
    rows = (await session.scalars(select(RecordingParticipant).order_by(RecordingParticipant.id))).all()
    assert [(p.name, p.email) for p in rows] == [("Анна", "anna@example.com"), ("Гость", None)]
    assert recording.participants_synced_at is not None
    await replace_participants(session, recording, [ParticipantData(name="Пётр")])
    # в таблице остаётся одна строка «Пётр»
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/domain/test_recordings.py -q` → `ModuleNotFoundError: vashfindir.domain.recordings`.

- [ ] **Шаг 3: реализовать модели и функции.** Решения, которые тесты не определяют:
  - `upsert_recording` и `upsert_recording_file` существующую строку возвращают; у файла обновляют только `download_url` и только пока статус не `stored`. Новый файл получает `next_attempt_at = utcnow()`.
  - Ключ схлопывания участника — `email.casefold()`, а без email — `name.strip().casefold()`; остаётся первая встреченная строка; строки без имени и без email отбрасываются.
  - `retry_delay(attempts) = min(15 мин × 2 ** min(attempts − 1, 7), 24 ч)` — ограничение показателя защищает от переполнения `timedelta`.
  - `storage_key`: расширение в нижнем регистре, если оно `isalnum()`, иначе `bin`.
  - `mark_file_failed` увеличивает `attempts`, обрезает текст ошибки до 4000 символов и делает `commit`; `mark_file_stored` очищает `error` и делает `commit`.
  - Коллекции `recording.files` и `recording.participants` в `domain/` не читать и не менять — только явные запросы; их читает админка.

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/domain/test_recordings.py -q` → все зелёные.

- [ ] **Шаг 5: сгенерировать и проверить миграцию.**

```bash
uv run alembic upgrade head
uv run alembic revision --autogenerate -m "recordings archive"
uv run alembic upgrade head && uv run alembic check
```

Ожидание: в файле `down_revision = 'd57c9002f78a'`, три `create_table` и индексы, изменений в других таблицах нет; `alembic check` пишет `No new upgrade operations detected.`

- [ ] **Шаг 6: коммит.** `git add vashfindir/db/models.py vashfindir/db/migrations/versions vashfindir/domain/recordings.py tests/domain/test_recordings.py && git commit -m "Добавить таблицы и операции архива записей"`

---

### Task 3: Адаптер Zoom

**Файлы:**
- Создать: `vashfindir/integrations/zoom.py`
- Тест: `tests/integrations/test_zoom.py`

**Интерфейсы:**
- Производит:

```python
class ZoomError(RuntimeError):      # __init__(self, code: str, detail: str = ""); атрибут code;
                                    # str(error) == code или "code: detail"
class ZoomUser(BaseModel):          # id: str; email: str = ""; first_name: str = ""; last_name: str = ""
class ZoomRecordingFile(BaseModel): # id: str = ""; file_type: str = ""; file_extension: str = "";
                                    # file_size: int = 0; download_url: str = ""; status: str = ""
class ZoomMeetingRecording(BaseModel):  # uuid: str; topic: str = ""; start_time: datetime;
                                        # duration: int = 0; recording_files: list[ZoomRecordingFile] = []
class ZoomParticipant(BaseModel):   # name: str = ""; user_email: str = ""

class ZoomClient:
    def __init__(self, session: ClientSession, *, account_id: str, client_id: str, client_secret: SecretStr) -> None
    async def list_users(self) -> list[ZoomUser]
    async def list_recordings(self, user_id: str, *, date_from: date, date_to: date) -> list[ZoomMeetingRecording]
    async def list_participants(self, meeting_uuid: str) -> list[ZoomParticipant]
    async def download(self, url: str, dest: Path) -> int   # число записанных байт
```

- [ ] **Шаг 1: написать падающие тесты.** Сессию подменять `MagicMock` по образцу `tests/integrations/test_bitrix24.py`: `session.post` отдаёт `{"access_token": "tok", "expires_in": 3600}`, `session.get` — ответы по очереди.

```python
async def test_token_is_fetched_once_with_basic_auth_and_reused():
    await client.list_users(); await client.list_users()
    assert session.post.call_count == 1
    args, kwargs = session.post.call_args
    assert args == ("https://zoom.us/oauth/token",)
    assert kwargs["params"] == {"grant_type": "account_credentials", "account_id": "acc"}
    assert kwargs["auth"] == BasicAuth("cid", "sec")
    assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}

async def test_list_recordings_follows_pages():
    # ответы: {"meetings": [M1], "next_page_token": "p2"}, {"meetings": [M2], "next_page_token": ""}
    result = await client.list_recordings("u1", date_from=date(2026, 12, 11), date_to=date(2026, 12, 14))
    assert [m.uuid for m in result] == ["uuid-1", "uuid-2"]
    assert result[0].start_time == datetime(2026, 12, 10, 9, 0, tzinfo=UTC)   # "2026-12-10T09:00:00Z"
    first, second = session.get.call_args_list
    assert str(first.args[0]) == "https://api.zoom.us/v2/users/u1/recordings"
    assert first.kwargs["params"] == {"page_size": "300", "from": "2026-12-11", "to": "2026-12-14"}
    assert second.kwargs["params"]["next_page_token"] == "p2"

async def test_list_recordings_splits_long_ranges_into_28_day_windows():
    # три ответа без next_page_token; встреча uuid-1 приходит и в первом, и во втором окне
    result = await client.list_recordings("u1", date_from=date(2026, 10, 1), date_to=date(2026, 12, 14))
    windows = [(c.kwargs["params"]["from"], c.kwargs["params"]["to"]) for c in session.get.call_args_list]
    assert windows == [
        ("2026-10-01", "2026-10-29"), ("2026-10-29", "2026-11-26"), ("2026-11-26", "2026-12-14")]
    assert [m.uuid for m in result] == ["uuid-1", "uuid-2"]              # без повторов

async def test_list_users_requests_active_users():
    assert str(session.get.call_args.args[0]) == "https://api.zoom.us/v2/users"
    assert session.get.call_args.kwargs["params"] == {"page_size": "300", "status": "active"}

async def test_participant_uuid_is_double_encoded_only_when_zoom_requires():
    await client.list_participants("/ab//cd==")
    assert str(session.get.call_args.args[0]) == (
        "https://api.zoom.us/v2/past_meetings/%252Fab%252F%252Fcd%253D%253D/participants")
    await client.list_participants("abc+d==")
    assert str(session.get.call_args.args[0]) == (
        "https://api.zoom.us/v2/past_meetings/abc%2Bd%3D%3D/participants")

@pytest.mark.parametrize(("status", "code"), [(401, "authorization_failed"), (429, "rate_limited"), (400, "http_400")])
async def test_api_errors_carry_code_and_zoom_message(status, code):
    # тело ответа: {"code": 4711, "message": "does not contain scopes:[user:read:list_users:admin]"}
    with pytest.raises(ZoomError) as error:
        await client.list_users()
    assert error.value.code == code
    assert "user:read:list_users:admin" in str(error.value) and "tok" not in str(error.value)

async def test_token_is_refetched_after_401():
    # первый GET 401, затем повторный вызов list_users → session.post.call_count == 2

async def test_network_error_hides_details():
    session.get.side_effect = ClientConnectionError("Bearer tok")
    with pytest.raises(ZoomError, match="^network_error$") as error:
        await client.list_users()
    assert error.value.__suppress_context__

async def test_download_streams_to_file_and_returns_size(tmp_path):
    # ответ 200, content_type "video/mp4", чанки b"ab", b"cde"
    assert await client.download("https://zoom.us/rec/download/x", dest) == 5
    assert dest.read_bytes() == b"abcde"
    assert session.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok"}

async def test_download_rejects_html_login_page_and_http_errors(tmp_path):
    # 200 + content_type "text/html" → ZoomError с code "download_not_authorized"
    # 404 → ZoomError с code "http_404"
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/integrations/test_zoom.py -q` → `ModuleNotFoundError: vashfindir.integrations.zoom`.

- [ ] **Шаг 3: реализовать `vashfindir/integrations/zoom.py`.** Решения, которые тесты не определяют:
  - Токен кэшируется до `expires_in − 60` секунд; при ответе 401 кэш сбрасывается.
  - Запросы API: таймаут `ClientTimeout(total=30, connect=5)`, `allow_redirects=False`. Постраничный обход по `next_page_token`, пока он непустой.
  - `list_recordings` делит период на окна: `to = min(from + 28 дней, date_to)`, следующее окно начинается с `to` предыдущего (граничный день общий, чтобы не зависеть от того, включает ли Zoom границу); результат без повторов по `uuid`. 28 дней — месяц при любом способе счёта.
  - uuid встречи: `quote(uuid, safe="")`, а если uuid начинается с `/` или содержит `//` — `quote` дважды. Готовый адрес передавать как `yarl.URL(url, encoded=True)`, иначе aiohttp перекодирует его.
  - Скачивание: таймаут `ClientTimeout(total=None, sock_connect=10, sock_read=60)`, перенаправления включены (aiohttp сам снимает `Authorization` при переходе на другой хост), чтение `response.content.iter_chunked(1 << 20)`, открытие и запись файла через `asyncio.to_thread`.
  - Текст ошибки Zoom (`message` из тела, до 300 символов) добавляется к коду через `": "`. Сетевые ошибки — `raise ZoomError("network_error") from None`.

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/integrations/test_zoom.py -q` → все зелёные.

- [ ] **Шаг 5: коммит.** `git add vashfindir/integrations/zoom.py tests/integrations/test_zoom.py && git commit -m "Добавить адаптер Zoom для облачных записей"`

---

### Task 4: Адаптер S3

**Файлы:**
- Создать: `vashfindir/integrations/s3_storage.py`
- Тест: `tests/integrations/test_s3_storage.py`

**Интерфейсы:**
- Потребляет: `Settings` из задачи 1.
- Производит:

```python
class S3Storage:
    def __init__(self, client: Any, bucket: str) -> None
    async def upload_file(self, path: Path, key: str) -> None
    async def size(self, key: str) -> int
    def presigned_url(self, key: str, *, expires_in: int) -> str

def create_s3_storage(settings: Settings) -> S3Storage
```

- [ ] **Шаг 1: написать падающие тесты** (клиент — `MagicMock`; `RECORDINGS` — тот же словарь, что в задаче 1)

```python
async def test_upload_sets_content_type_from_extension(tmp_path):
    await storage.upload_file(path, "recordings/2026/12/1/2.mp4")
    client.upload_file.assert_called_once_with(
        str(path),
        "vf-recordings",
        "recordings/2026/12/1/2.mp4",
        ExtraArgs={"ContentType": "video/mp4"},
    )
    await storage.upload_file(path, "recordings/2026/12/1/3.bin")
    assert client.upload_file.call_args.kwargs["ExtraArgs"] == {
        "ContentType": "application/octet-stream"
    }


async def test_size_reads_content_length():
    client.head_object.return_value = {"ContentLength": 5}
    assert await storage.size("k") == 5
    client.head_object.assert_called_once_with(Bucket="vf-recordings", Key="k")


def test_presigned_url_is_a_get_with_ttl():
    client.generate_presigned_url.return_value = "https://signed"
    assert storage.presigned_url("k", expires_in=600) == "https://signed"
    client.generate_presigned_url.assert_called_once_with(
        "get_object", Params={"Bucket": "vf-recordings", "Key": "k"}, ExpiresIn=600
    )


def test_created_storage_signs_urls_for_custom_endpoint_offline():
    storage = create_s3_storage(Settings.model_validate(RECORDINGS))
    url = storage.presigned_url("recordings/2026/12/1/2.mp4", expires_in=600)
    assert "storage.yandexcloud.net" in url and "vf-recordings" in url
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url and "X-Amz-Expires=600" in url
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/integrations/test_s3_storage.py -q` → `ModuleNotFoundError`.

- [ ] **Шаг 3: реализовать.** `upload_file` и `size` — через `asyncio.to_thread`; тип содержимого — `mimetypes.guess_type`, запасной `application/octet-stream`. Клиент в `create_s3_storage`:

```python
boto3.client(
    "s3",
    endpoint_url=settings.s3_endpoint_url,
    region_name=settings.s3_region,
    aws_access_key_id=settings.s3_access_key_id,
    aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
    # boto3 1.36+ по умолчанию шлёт контрольные суммы, которые S3-совместимые
    # хранилища вне AWS могут отклонять.
    config=Config(
        signature_version="s3v4",
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    ),
)
```

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/integrations/test_s3_storage.py -q && uv run mypy vashfindir/` → зелёные.

- [ ] **Шаг 5: коммит.** `git add vashfindir/integrations/s3_storage.py tests/integrations/test_s3_storage.py && git commit -m "Добавить адаптер S3-хранилища"`

---

### Task 5: Сценарий синхронизации

**Файлы:**
- Создать: `vashfindir/modules/recordings/__init__.py`, `vashfindir/modules/recordings/dto.py`, `vashfindir/modules/recordings/use_cases.py`, `tests/modules/recordings/__init__.py`
- Тест: `tests/modules/recordings/test_use_cases.py`

**Интерфейсы:**
- Потребляет: всё из блоков «Производит» задач 2, 3 и 4; `UseCaseError` из `vashfindir/core/exceptions.py`.
- Производит:

```python
class DiscoveryResult(BaseModel):   # dto.py, frozen
    recordings: int                 # сколько встреч вернул Zoom
    failed_users: list[str]         # id пользователей Zoom, запрос по которым упал

class SyncRecordingsUseCase:
    def __init__(self, zoom: ZoomClient, storage: S3Storage, *, lookback_days: int, tmp_dir: Path) -> None
    async def discover(self, session: AsyncSession, *, date_from: date, date_to: date) -> DiscoveryResult
    async def transfer(self, session: AsyncSession) -> bool   # True — остались файлы, нужен ещё один запуск
    async def execute(self, session: AsyncSession) -> bool    # discover за lookback_days, затем transfer
```

- [ ] **Шаг 1: написать падающие тесты.** В файле теста два двойника: `FakeZoom` (словари `recordings` по id пользователя и `participants` по uuid, `content` по `download_url`, множество `failing_users`, счётчики `downloads` и `participant_calls`, список `requested` с тройками `(user_id, date_from, date_to)`; `download` пишет байты в `dest` и возвращает их число) и `FakeStorage` (словарь `objects`, флаг `fail`, `upload_file` читает файл с диска). Базовый набор: пользователь `u1` «Анна Иванова» `anna@example.com`; встреча `uuid-1`, «Планёрка», `2026-12-10T09:00:00Z`, 45 минут, файлы `f1` (`MP4`, 5 байт, `completed`) и `f2` (`TRANSCRIPT`, `VTT`, 3 байта, `completed`); участники «Анна Иванова» и «Гость».

```python
async def test_sync_stores_recording_files_and_participants(session, tmp_path):
    assert await use_case.execute(session) is False
    recording = (await session.scalars(select(Recording))).one()
    assert (recording.source, recording.external_id, recording.topic) == ("zoom", "uuid-1", "Планёрка")
    assert recording.started_at == datetime(2026, 12, 10, 9, 0) and recording.duration_minutes == 45
    assert (recording.host_name, recording.host_email) == ("Анна Иванова", "anna@example.com")
    files = (await session.scalars(select(RecordingFile).order_by(RecordingFile.id))).all()
    assert [f.status for f in files] == ["stored", "stored"]
    assert storage.objects == {
        f"recordings/2026/12/{recording.id}/{files[0].id}.mp4": b"video",
        f"recordings/2026/12/{recording.id}/{files[1].id}.vtt": b"vtt"}
    assert len((await session.scalars(select(RecordingParticipant))).all()) == 2
    assert list(tmp_path.iterdir()) == []                       # временных файлов не осталось

async def test_second_sync_adds_nothing_and_downloads_nothing(session, tmp_path):
    await use_case.execute(session); await use_case.execute(session)
    assert zoom.downloads == 2 and zoom.participant_calls == 1  # по одному разу

async def test_file_still_processing_is_picked_up_later(session, tmp_path):
    # f2 сначала со status="processing" → после первого запуска в БД один файл;
    # затем f2 становится "completed" → после второго запуска оба stored, zoom.downloads == 2

async def test_upload_failure_marks_file_failed_and_cleans_up(session, tmp_path):
    storage.fail = True
    assert await use_case.execute(session) is False
    assert {f.status for f in files} == {"failed"} and all(f.attempts == 1 and f.error for f in files)
    assert list(tmp_path.iterdir()) == []
    storage.fail = False
    await use_case.execute(session)                             # пауза 15 минут ещё не прошла
    assert zoom.downloads == 2 and {f.status for f in files} == {"failed"}

async def test_truncated_download_is_not_marked_stored(session, tmp_path):
    # встреча с одним файлом: Zoom заявляет file_size=5, download отдаёт 3 байта (как HTML-страница входа)
    assert file.status == "failed" and "size mismatch" in file.error and storage.objects == {}

async def test_participants_failure_does_not_block_files(session, tmp_path):
    # list_participants бросает ZoomError("http_404") → файлы stored,
    # participants_synced_at is None; после исправления следующий запуск участников сохраняет

async def test_batch_limit_reports_remaining_files(session, tmp_path):
    # встреча с 7 готовыми файлами
    assert await use_case.execute(session) is True and len(storage.objects) == 5
    assert await use_case.execute(session) is False and len(storage.objects) == 7

async def test_one_failing_user_does_not_stop_the_rest(session, tmp_path):
    # пользователи u0 (list_recordings бросает ZoomError("http_400")) и u1 → запись u1 сохранена

async def test_sync_fails_when_every_user_fails(session, tmp_path):
    with pytest.raises(UseCaseError, match="http_400"):
        await use_case.execute(session)

async def test_discover_registers_history_without_downloading(session, tmp_path):
    period = {"date_from": date(2024, 1, 1), "date_to": date(2026, 12, 14)}
    assert await use_case.discover(session, **period) == DiscoveryResult(recordings=1, failed_users=[])
    assert zoom.requested == [("u1", date(2024, 1, 1), date(2026, 12, 14))]
    assert zoom.downloads == 0 and [f.status for f in files] == ["pending", "pending"]
    await use_case.discover(session, **period)       # повтор: строк в обеих таблицах не прибавилось

async def test_discover_reports_failed_users(session, tmp_path):
    # u0 падает с ZoomError("rate_limited"), u1 отвечает
    assert result == DiscoveryResult(recordings=1, failed_users=["u0"])
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/modules/recordings -q` → `ModuleNotFoundError`.

- [ ] **Шаг 3: реализовать `dto.py` и три метода `SyncRecordingsUseCase`.** `execute` вызывает `discover` за период от `utcnow().date() - timedelta(days=lookback_days)` до сегодня и возвращает результат `transfer`. Пункты 1–2 — это `discover`, пункты 3–4 — `transfer`:
  1. Пользователи из `zoom.list_users()`; для каждого — `zoom.list_recordings(user.id, date_from=date_from, date_to=date_to)`. `ZoomError` по одному пользователю — `logger.warning` с id пользователя и кодом, id попадает в `failed_users`, переход к следующему. Если пользователи есть и ошибку вернули все — `UseCaseError(f"zoom: all users failed: {последняя ошибка}")`.
  2. Для каждой встречи: `upsert_recording` (`started_at` — `start_time`, переведённый в наивный UTC; организатор — имя и фамилия пользователя через пробел и его email); `upsert_recording_file` для файлов со `status == "completed"`, непустыми `id` и `download_url`; если `participants_synced_at is None` — `list_participants` и `replace_participants` (каждый участник — `ParticipantData(name=..., email=user_email or None)`), при `ZoomError` — `logger.warning` с id записи и кодом. `commit` после каждой встречи.
  3. `due = await list_due_files(session, now=utcnow(), limit=SYNC_BATCH_FILES + 1)`; перенести первые `SYNC_BATCH_FILES`; вернуть `len(due) > SYNC_BATCH_FILES`.
  4. Перенос одного файла: путь `tmp_dir / f"{file.id}.part"` (каталог создавать при необходимости); `size = await zoom.download(...)`; если `file.size_bytes` ненулевой и не равен `size` — `UseCaseError(f"size mismatch: zoom={file.size_bytes}, downloaded={size}")`; `upload_file`; если `storage.size(key) != size` — `UseCaseError(f"size mismatch: downloaded={size}, stored={...}")`; `mark_file_stored(..., size_bytes=size)`. Любое исключение переноса — `logger.warning` с id файла и `mark_file_failed(session, file, str(exc), now=utcnow())`. В `finally` временный файл удаляется (`missing_ok=True`, через `asyncio.to_thread`).

  Рядом с путём временного файла оставить комментарий: `# ponytail: файл целиком на диске; при нехватке места — потоковая multipart-загрузка`.

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/modules/recordings -q` → все зелёные.

- [ ] **Шаг 5: коммит.** `git add vashfindir/modules/recordings tests/modules/recordings && git commit -m "Добавить сценарий переноса записей Zoom в S3"`

---

### Task 6: Worker — обработчик и расписание

**Файлы:**
- Изменить: `vashfindir/apps/worker/handlers.py`, `vashfindir/apps/worker/__main__.py`
- Тест: `tests/apps/worker/test_recordings_handler.py`

**Интерфейсы:**
- Потребляет: `SyncRecordingsUseCase` (задача 5), `ZoomClient`, `create_s3_storage`, `RECORDINGS_SYNC_JOB`, `RECORDINGS_SYNC_INTERVAL`, `ensure_scheduled` и `enqueue_job` из `vashfindir/domain/jobs.py`.
- Производит в `handlers.py`:

```python
def build_recordings_use_case(settings: Settings, http_session: ClientSession) -> SyncRecordingsUseCase
def build_recordings_handler(use_case: SyncRecordingsUseCase) -> Handler
async def schedule_recordings_sync(session: AsyncSession) -> None
```

- [ ] **Шаг 1: написать падающие тесты** (use case — объект с `execute = AsyncMock(return_value=...)`)

```python
async def test_handler_requeues_itself_when_files_remain(session):
    await build_recordings_handler(use_case_returning(True))(job, session)
    pending = (await session.scalars(select(Job).where(
        Job.type == RECORDINGS_SYNC_JOB, Job.status == JobStatus.PENDING))).all()
    assert len(pending) == 1 and pending[0].run_at <= utcnow()

async def test_handler_does_not_requeue_when_done(session):
    # execute вернул False → pending-задач recordings_sync нет

async def test_schedule_creates_single_job_in_15_minutes(session):
    await schedule_recordings_sync(session); await schedule_recordings_sync(session)
    jobs = (await session.scalars(select(Job).where(Job.type == RECORDINGS_SYNC_JOB))).all()
    assert len(jobs) == 1
    assert timedelta(minutes=14) < jobs[0].run_at - utcnow() <= timedelta(minutes=15)
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/apps/worker/test_recordings_handler.py -q` → `ImportError`.

- [ ] **Шаг 3: реализовать.**
  - `build_recordings_handler`: вызвать `execute`; при `True` — `enqueue_job(session, RECORDINGS_SYNC_JOB)` и `session.commit()`.
  - `schedule_recordings_sync`: `ensure_scheduled(session, RECORDINGS_SYNC_JOB, RECORDINGS_SYNC_INTERVAL)` и `session.commit()`.
  - В `_run` (`__main__.py`): переменную `reconcile` заменить списком `reconcilers`; в `run_loop` передавать функцию, которая вызывает их по очереди. Сборку вынести в `build_recordings_use_case` (`handlers.py`): `ZoomClient(http_session, account_id=..., client_id=..., client_secret=...)`, `create_s3_storage(settings)`, `SyncRecordingsUseCase(..., lookback_days=settings.recordings_sync_lookback_days, tmp_dir=Path(settings.recordings_tmp_dir))` — её же использует команда из задачи 7. При `settings.recordings_configured` вызвать её, зарегистрировать обработчик под `RECORDINGS_SYNC_JOB` и добавить `schedule_recordings_sync` первым в `reconcilers`. Существующую сборку атрибуции не менять, её функцию добавить в тот же список.
  - Текст лога в `run_loop` заменить на `"Could not reconcile scheduled jobs"`.

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/apps/worker -q` → все зелёные. Вручную: `WORKER_ENABLED=true uv run python -m vashfindir.apps.worker` без параметров Zoom запускается как раньше и не создаёт задач `recordings_sync`.

- [ ] **Шаг 5: коммит.** `git add vashfindir/apps/worker tests/apps/worker/test_recordings_handler.py && git commit -m "Подключить перенос записей к worker"`

---

### Task 7: Команда загрузки истории

**Файлы:**
- Создать: `vashfindir/apps/worker/backfill_recordings.py`
- Тест: `tests/apps/worker/test_backfill_recordings.py`

**Интерфейсы:**
- Потребляет: `SyncRecordingsUseCase.discover`, `DiscoveryResult` (задача 5); `build_recordings_use_case` (задача 6).
- Производит: `async def backfill(use_case: SyncRecordingsUseCase, session: AsyncSession, date_from: date) -> int` (код завершения), `def main() -> None`. Запуск: `uv run python -m vashfindir.apps.worker.backfill_recordings 2024-01-01`.

- [ ] **Шаг 1: написать падающие тесты** (use case — объект с `discover = AsyncMock(...)`)

```python
async def test_backfill_discovers_from_given_date_until_today(session):
    # discover вернул DiscoveryResult(recordings=3, failed_users=[])
    assert await backfill(use_case, session, date(2024, 1, 1)) == 0
    use_case.discover.assert_awaited_once_with(
        session, date_from=date(2024, 1, 1), date_to=utcnow().date()
    )


async def test_backfill_names_failed_users_and_exits_nonzero(session, caplog):
    # discover вернул DiscoveryResult(recordings=3, failed_users=["u0"])
    assert await backfill(use_case, session, date(2024, 1, 1)) == 1
    assert "u0" in caplog.text


@pytest.mark.parametrize("argv", [[], ["не-дата"], ["2999-01-01"]])
def test_main_rejects_missing_invalid_or_future_date(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["backfill_recordings", *argv])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code not in (0, None)
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/apps/worker/test_backfill_recordings.py -q` → `ModuleNotFoundError`.

- [ ] **Шаг 3: реализовать.**
  - `backfill`: вызвать `discover` до `utcnow().date()`; `logger.info` — сколько встреч найдено и что файлы переносит worker; при непустом `failed_users` — `logger.error` с их id и советом запустить команду ещё раз, код 1; иначе код 0.
  - `main`: `logging.basicConfig` как в остальных точках входа; `argparse` с одним позиционным аргументом-датой (`date.fromisoformat`, дата не из будущего) — разбор аргументов идёт первым; затем `get_settings()`, при `not settings.recordings_configured` — `SystemExit("Параметры Zoom и S3 не заданы в .env.")`; `ClientSession`, `create_session_factory()`, `build_recordings_use_case`, `raise SystemExit(код)`.

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/apps/worker -q` → все зелёные.

- [ ] **Шаг 5: коммит.** `git add vashfindir/apps/worker/backfill_recordings.py tests/apps/worker/test_backfill_recordings.py && git commit -m "Добавить команду загрузки истории записей Zoom"`

---

### Task 8: Админка — список, карточка, открытие файла

**Файлы:**
- Создать: `vashfindir/apps/admin/routes/recordings.py`, `vashfindir/apps/admin/templates/recordings.html`, `vashfindir/apps/admin/templates/recording_detail.html`, `vashfindir/modules/recordings/dialogs.py`
- Изменить: `vashfindir/apps/admin/app.py`, `vashfindir/apps/admin/__main__.py`, `vashfindir/apps/admin/templates/layouts/app.html`
- Тест: `tests/apps/admin/test_recordings_pages.py`

**Интерфейсы:**
- Потребляет: `list_recordings`, `count_files_by_status`, `get_recording`, `get_recording_file`, `RecordingFileStatus` (задача 2); `S3Storage.presigned_url`, `create_s3_storage` (задача 4).
- Производит:
  - `create_admin_app(..., recordings_storage: S3Storage | None = None)`; хранилище лежит в `app.state.recordings_storage`.
  - Маршруты: `GET /admin/recordings`, `GET /admin/recordings/{recording_id}`, `GET /admin/recordings/files/{file_id}/open`.
  - `dialogs.py`: `RECORDING_FILE_STATUS_LABELS` (`pending` → «Ожидает», `stored` → «Сохранён», `failed` → «Ошибка»), `RECORDING_FILE_TYPE_LABELS` (`MP4` → «Видео», `M4A` → «Аудио», `TRANSCRIPT` → «Транскрипт», `CHAT` → «Чат», `TIMELINE` → «Таймлайн»), `def format_moscow(value: datetime) -> str` — наивный UTC в `ДД.ММ.ГГГГ ЧЧ:ММ` по `Europe/Moscow`.

- [ ] **Шаг 1: написать падающие тесты.** Фикстуры `session_factory`, `_extract_csrf`, `_login` — по образцу `tests/apps/admin/test_slides_pages.py`. Клиент создаётся с `Settings`, включающими словарь `RECORDINGS` из задачи 1, и двойником хранилища, у которого `presigned_url(key, *, expires_in)` возвращает `f"https://s3.example/{key}?ttl={expires_in}"`. Данные: запись «Планёрка», `started_at=datetime(2026, 12, 10, 9, 0)`, 45 минут, организатор «Анна Иванова», участники «Анна Иванова» и «Гость»; файл `MP4` сохранён с ключом `recordings/2026/12/1/1.mp4`, файл `TRANSCRIPT` в статусе `failed` с ошибкой `size mismatch: zoom=5, downloaded=3`.

```python
def test_recordings_require_auth(client):
    response = client.get("/admin/recordings", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/admin/login")


def test_list_shows_when_who_and_progress(client):
    text = client.get("/admin/recordings").text
    for expected in ("10.12.2026 12:00", "Планёрка", "Анна Иванова", "Гость", "45 мин", "1 из 2"):
        assert expected in text
    assert re.search(r'href="/admin/recordings"[^>]* aria-current="page"', text)


def test_empty_list_has_placeholder(empty_client):
    assert "Пока нет записей." in empty_client.get("/admin/recordings").text


def test_list_is_paged_and_shows_file_counters(many_client):
    # базовая запись с двумя файлами + ещё 101 запись без файлов (всего 102)
    first = many_client.get("/admin/recordings").text
    assert 'href="/admin/recordings?page=2"' in first
    assert "Сохранено: 1" in first and "Ожидает: 0" in first and "Ошибок: 1" in first
    second = many_client.get("/admin/recordings?page=2").text
    assert 'href="/admin/recordings?page=1"' in second
    assert 'href="/admin/recordings?page=3"' not in second
    assert 'href="/admin/recordings?page=2"' in many_client.get("/admin/recordings?page=abc").text


def test_detail_lists_participants_and_files(client):
    text = client.get(f"/admin/recordings/{recording_id}").text
    for expected in (
        "Гость",
        "Видео",
        "Сохранён",
        "Транскрипт",
        "Ошибка",
        "size mismatch: zoom=5, downloaded=3",
    ):
        assert expected in text
    assert f'href="/admin/recordings/files/{stored_file_id}/open"' in text
    assert f'href="/admin/recordings/files/{failed_file_id}/open"' not in text


def test_open_redirects_to_ten_minute_link(client):
    response = client.get(f"/admin/recordings/files/{stored_file_id}/open", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "https://s3.example/recordings/2026/12/1/1.mp4?ttl=600"


def test_open_returns_404_for_unstored_unknown_or_unconfigured(client, client_without_storage):
    assert client.get(f"/admin/recordings/files/{failed_file_id}/open").status_code == 404
    assert client.get("/admin/recordings/files/9999/open").status_code == 404
    assert client.get("/admin/recordings/9999").status_code == 404
    assert (
        client_without_storage.get(f"/admin/recordings/files/{stored_file_id}/open").status_code
        == 404
    )


def test_menu_item_is_hidden_until_configured(client_without_settings):
    assert 'href="/admin/recordings"' not in client_without_settings.get("/admin/").text
```

- [ ] **Шаг 2: убедиться, что падают.** `uv run pytest tests/apps/admin/test_recordings_pages.py -q` → `TypeError: create_admin_app() got an unexpected keyword argument 'recordings_storage'`.

- [ ] **Шаг 3: реализовать.**
  - Маршруты — тонкие, по образцу `routes/slides.py`. Открытие файла: 404, если файла нет, статус не `stored`, нет `storage_key` или хранилище не настроено; иначе `logger.info("Recording file %s opened by %s", file_id, логин из сессии)` и `RedirectResponse(storage.presigned_url(key, expires_in=600), status_code=303)`.
  - Страницы списка: параметр `page` (целое от 1, иначе 1); запрашивать 101 запись со смещением `(page − 1) × 100`, показывать 100; ссылка «Старее →» при наличии 101-й, «← Новее» при `page > 1`. Над таблицей строка счётчиков из `count_files_by_status`: `Сохранено: N · Ожидает: N · Ошибок: N`.
  - Шаблоны наследуют `layouts/app.html`. Список: колонки «Начало (Москва)», «Тема» (ссылка на карточку), «Организатор», «Участники» (имена через запятую), «Длительность» (`45 мин`), «Файлы» (`<сохранено> из <всего>`, красный статус при наличии `failed`); при пустом списке — «Пока нет записей.»; пустая тема показывается как «Без темы». Карточка: тема, начало, длительность, организатор, список участников, таблица файлов (тип, размер, статус, текст ошибки, ссылка «Открыть» только у сохранённых) и ссылка «← Все записи».
  - В `layouts/app.html` добавить в список пункт `('/admin/recordings', 'Записи')`, показывать при `request.app.state.settings.recordings_configured`.
  - В `app.py` — параметр, `app.state.recordings_storage`, `include_router`. В `__main__.py` — `create_s3_storage(settings) if settings.recordings_configured else None`.

- [ ] **Шаг 4: убедиться, что проходят.** `uv run pytest tests/apps/admin -q` → все зелёные.

- [ ] **Шаг 5: коммит.** `git add vashfindir/apps/admin vashfindir/modules/recordings/dialogs.py tests/apps/admin/test_recordings_pages.py && git commit -m "Добавить раздел записей в админку"`

---

### Task 9: Полная проверка, включение на сервере и загрузка истории

- [ ] **Шаг 1: полный прогон.** `uv run ruff check . && uv run ruff format --check . && uv run mypy vashfindir/ && uv run pytest` → всё зелёное, тестов больше 223.

- [ ] **Шаг 2: локальная проверка на реальных данных.** Заполнить в локальном `.env` параметры Zoom и S3 из задачи 0, `WORKER_ENABLED=true`. В очередь вручную поставить задачу и запустить worker:

```bash
uv run python -c "
import asyncio
from vashfindir.db.session import create_session_factory
from vashfindir.domain.jobs import enqueue_job
async def main():
    async with create_session_factory()() as s:
        await enqueue_job(s, 'recordings_sync'); await s.commit()
asyncio.run(main())"
uv run python -m vashfindir.apps.worker
```

Ожидание: в бакете появились объекты `recordings/<год>/<месяц>/...`, в `/admin/recordings` — записи с участниками, файл открывается по ссылке, каталог `data/tmp/recordings` пуст.

- [ ] **Шаг 3 (владелец сервера): хранилище.** Бакет приватный, шифрование на стороне хранилища включено, добавлено правило жизненного цикла для объектов с префиксом `recordings/` (перевод в холодный класс через выбранное число дней) и правило удаления незавершённых составных загрузок (они остаются, если worker остановили посреди переноса). Бакет не делить с локальным стендом: ключи объектов строятся из id в БД и у двух баз совпадут.

- [ ] **Шаг 4 (владелец сервера): включение.** После слияния в `master` и автодеплоя добавить переменные через `deploy/update-env.sh`. Проверить `df -h /opt/vashfindir` — свободного места больше, чем самый большой файл записи. Перезапустить `vf-materials-worker` и `vf-materials-admin`.

- [ ] **Шаг 5: проверка на сервере.** Через 15–20 минут: `journalctl -u vf-materials-worker -n 50` без ошибок `recordings_sync`, в админке раздел «Записи» показывает свежие созвоны, файл открывается.

- [ ] **Шаг 6 (владелец сервера): загрузка истории.** Убедиться, что в S3 хватает места и бюджета на объём из шага 3а задачи 0. Запустить с датой самой старой записи:

```bash
cd /opt/vashfindir && .venv/bin/python -m vashfindir.apps.worker.backfill_recordings 2024-01-01
```

Ожидание: в логе число найденных встреч и код завершения 0. При ненулевом коде запустить команду ещё раз — повтор безопасен. Дальше файлы переносит worker; ход виден в счётчиках над списком в `/admin/recordings`. Готово, когда «Ожидает: 0»; строки с «Ошибок» открыть и прочитать текст ошибки в карточке.
