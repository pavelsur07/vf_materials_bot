# Ваш Финдир — сервисы для бизнеса

Платформа сервисов для бизнеса: Telegram-бот, публичное API для интеграций,
веб-админка и фоновый воркер. Всё — в одном репозитории: общий конфиг `.env`,
общая SQLite (WAL) и единый автодеплой. Бот — один из каналов доставки и один
из процессов платформы, а не монолит.

Стек: Python 3.12+, aiogram 3.x, SQLite (SQLAlchemy 2.x async + Alembic),
uv, ruff, mypy, pytest. Правила разработки — в [AGENTS.md](AGENTS.md).

## Структура

```
vashfindir/             # корневой пакет платформы
├── core/               # конфиг и исключения
├── db/                 # модели, session factory, миграции Alembic
├── domain/             # кросс-модульная бизнес-логика (чистые функции/классы)
├── modules/            # бизнес-модули (mini-apps)
│   └── onboarding/     # сценарий старта и проверки подписки
├── agents/             # ИИ-агенты: интерфейс, регистр, оркестратор
├── knowledge/          # база знаний (RAG)
├── integrations/       # адаптеры для внешних API (Telegram, MOEX, ЦБ и др.)
└── apps/               # процессы (deployable units) — «сервисы»
    ├── bot/            # Telegram-бот: __main__.py, handlers/, middlewares/
    ├── admin/          # веб-админ-панель (FastAPI): python -m vashfindir.apps.admin
    ├── api/            # публичное API для бизнес-интеграций: python -m vashfindir.apps.api
    └── worker/         # фоновый воркер (очередь jobs): python -m vashfindir.apps.worker

data/                   # локальная SQLite (в git не коммитится)
deploy/                 # nginx-конфиг и systemd-юниты для прода
tests/                  # зеркалит структуру vashfindir/
```

## Быстрый старт (локально)

1. Установить [uv](https://docs.astral.sh/uv/):
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```
2. Создать `.env` и вписать токен от @BotFather:
   ```bash
   cp .env.example .env   # затем вписать BOT_TOKEN
   ```
3. Установить зависимости и применить миграции:
   ```bash
   uv sync
   uv run alembic upgrade head
   ```
4. Запустить бота (по умолчанию `MODE=polling`):
   ```bash
   uv run python -m vashfindir.apps.bot
   ```

## Веб-админка

Минимальная админ-панель на FastAPI живёт в `vashfindir/apps/admin/` и
запускается отдельным процессом (`python -m vashfindir.apps.admin`).
Авторизация — логин/пароль (bcrypt-хэш в `.env`), сессия — подписанная кука,
на формах — CSRF-токен.

1. В `.env` задать:
   ```bash
   deploy/admin-password.sh   # спросит пароль и сам запишет ADMIN_PASSWORD_HASH в .env
   ```
   и вписать (один раз):
   ```bash
   ADMIN_SECRET_KEY=$(openssl rand -hex 32)
   ADMIN_USERNAME=admin
   ```
   Альтернатива без обновления `.env`: `uv run python -m vashfindir.apps.admin.hashpw`
   (интерактивно или `printf '%s' 'пароль' | uv run python -m vashfindir.apps.admin.hashpw`).
2. Локально: `uv run python -m vashfindir.apps.admin` → http://127.0.0.1:8082/admin/
3. На сервере (первый раз): скопировать юнит и включить сервис, обновить nginx:
   ```bash
   sudo cp deploy/vf-materials-bot-admin.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now vf-materials-bot-admin
   ```
   Nginx проксирует `/admin/` → `127.0.0.1:8082` (см. `deploy/nginx-mybot.conf`).
   Дальше `deploy/deploy.sh` перезапускает оба сервиса автоматически.

Админка — самодостаточный островок: роуты тонкие, логика в `vashfindir/domain/`.
Удаление `vashfindir/apps/admin/` + юнита + блока nginx возвращает проект
в исходное состояние.

## Публичное API (apps/api) и воркер (apps/worker)

Машинные endpoint'ы для бизнес-интеграций живут в отдельном процессе
`python -m vashfindir.apps.api` (порт 8083), а не в админке. Аутентификация —
токен в заголовке `x-api-token` (принимается и legacy `x-lead-token` с
`LEAD_API_TOKEN`, так что сайт-источник лидов интеграцию не меняет). Первый
endpoint — `POST /api/leads`: сайт шлёт готовый текст, сервис пересылает его
в Telegram. Nginx проксирует `/api/` → `127.0.0.1:8083`.

Воркер (`python -m vashfindir.apps.worker`) — отдельный процесс, который
забирает задачи из очереди `jobs` в общей SQLite: сервисы кладут (`enqueue_job`
из `vashfindir/domain/jobs.py`), воркер выполняет по реестру
`vashfindir/apps/worker/handlers.py` и отмечает done/failed. Включается флагом
`WORKER_ENABLED=true` в `.env` (тогда его перезапускает `deploy/deploy.sh`).

## Проверки перед коммитом

```bash
uv run ruff check --fix .
uv run ruff format --check
uv run mypy vashfindir/
uv run pytest
```

## Деплой

Сервер: `109.73.204.179`. Платформа lives в `/opt/vashfindir`.

### Что обновляется автоматически, а что вручную

- **Код и инфраструктура** — автоматически. При пуше в `master` GitHub
  Actions запускает `deploy/deploy.sh` на сервере: он тянет код, синкает
  systemd-юниты, sudoers и nginx-конфиг из репозитория, ставит зависимости,
  применяет миграции и перезапускает сервисы по флагам в `.env`.
- **`.env`** — только вручную. `.env` не в репозитории, секреты не попадают в
  GitHub. Обновляй через `deploy/update-env.sh`.

### Первичная настройка сервера (один раз)

Запусти на локальной машине:

```bash
deploy/setup-from-local.sh
```

Скрипт спросит пароль root, настроит `deploy_user`, sudoers, склонирует репо,
установит зависимости, применит миграции и настроит systemd.

После этого скопируй `.env`:

```bash
deploy/update-env.sh
```

### Обновить `.env` на сервере

```bash
deploy/update-env.sh
```

Это копирует локальный `.env` на сервер и перезапускает сервис.

### Обновить код на сервере

Просто запушь в `main`:

```bash
git push origin main
```

GitHub Actions сам выполнит `git pull`, `uv sync`, миграции и перезапустит
сервис. Статус деплоя смотри во вкладке **Actions** репозитория.

Если хочешь обновить код вручную на сервере:

```bash
ssh -i ~/.ssh/vf_materials_bot_deploy deploy_user@109.73.204.179
sudo deploy/deploy.sh
```

### Проверить статус и логи

```bash
ssh -i ~/.ssh/vf_materials_bot_deploy deploy_user@109.73.204.179 'sudo systemctl is-active vf-materials-bot'
ssh -i ~/.ssh/vf_materials_bot_deploy deploy_user@109.73.204.179 'sudo journalctl -u vf-materials-bot -n 50 --no-pager'
```

### Настройка GitHub Actions

В репозитории → Settings → Secrets and variables → Actions добавь:

- `SSH_HOST` — `109.73.204.179`
- `SSH_USER` — `deploy_user`
- `SSH_PRIVATE_KEY` — приватный ключ `~/.ssh/vf_materials_bot_deploy`
- `SSH_PORT` — `22` (опционально)

Публичный ключ уже должен лежать в `~deploy_user/.ssh/authorized_keys` на
сервере (это делает `setup-from-local.sh`).

### Webhook

Для продакшена в `.env` на сервере должен быть:

```
MODE=webhook
WEBHOOK_HOST=https://mybots.vashfindir.ru
WEBHOOK_PATH=/vashfindir
WEBHOOK_SECRET=<случайная строка>
```

Nginx проксирует `https://mybots.vashfindir.ru/vashfindir` на
`127.0.0.1:8081`. Конфиг ведётся в `deploy/nginx-mybot.conf` — деплой сам
ставит его на сервер (`nginx -t` + reload, старая версия бэкапится в
`/etc/vf-materials-backup`). Руками конфиг на сервере не правим.

## Мониторинг ошибок (GlitchTip / Sentry)

Сервисы отправляют необработанные исключения в GlitchTip через `sentry-sdk`.
Чтобы включить, добавь в `.env`:

```
GLITCHTIP_DSN=https://xxxx@glitchtip.example.com/1
GLITCHTIP_ENVIRONMENT=production
GLITCHTIP_TRACES_SAMPLE_RATE=0.0
```

Если `GLITCHTIP_DSN` пустой, отправка ошибок отключается.

## Полезные команды

```bash
uv run alembic revision --autogenerate -m "..."   # новая миграция
uv run alembic upgrade head                       # применить миграции
uv run pytest                                     # тесты
```

## Атрибуция и лид-магниты

Подключение каталога Telegram, настройка Bitrix24, запуск воркера и схема
выгрузок описаны в [инструкции по атрибуции](docs/attribution.md).

## Поиск по группам личного аккаунта Telegram

Локальная утилита обращается к Telegram API по MTProto через Telethon. Получите
`api_id` и `api_hash` своего приложения в [API development tools](https://my.telegram.org/apps).
Добавьте их в локальный `.env` как `TELEGRAM_API_ID` и `TELEGRAM_API_HASH`.
Токен бота и запуск остальных сервисов не требуются.

```bash
uv sync
uv run python -m vashfindir.apps.telegram_search login
uv run python -m vashfindir.apps.telegram_search groups
```

Отсканируйте QR-код из терминала в Telegram на телефоне через «Настройки» →
«Устройства» → «Подключить устройство». Если включена двухэтапная проверка,
введите пароль в терминале. Подставьте ID из вывода `groups` вместе со знаком минус.

```bash
uv run python -m vashfindir.apps.telegram_search read --group -1001234567890 --limit 10
uv run python -m vashfindir.apps.telegram_search search "ищу финансиста" --group -1001234567890 --group -1009876543210
uv run python -m vashfindir.apps.telegram_search logout
```

`search` использует текстовый поиск Telegram в каждой выбранной группе.
`read` запрашивает последние сообщения. Обе команды запрашивают до `--limit`
сообщений на группу, пропускают сообщения без текста и подписи и показывают
до `--limit` результатов суммарно, начиная с новых (по умолчанию 20, максимум 100).
Время местное. Для супергрупп выводятся ссылки на сообщения. Утилита не
отправляет сообщения и не записывает переписку в БД. Запрос может остаться
в истории команд терминала.

Файл `~/.vashfindir/telegram.session` даёт доступ к аккаунту. Храните его
только на доверенном компьютере, не передавайте другим людям. Команда
`logout` завершает сеанс и удаляет файл. При потере доступа к компьютеру
отзовите сеанс через «Устройства» в Telegram.

### Раздел Telegram в админке

После настройки TELEGRAM_API_ID и TELEGRAM_API_HASH перезапустите админку.
В разделе «Telegram» (`/admin/telegram`) выберите «Подключить по QR-коду»,
подтвердите вход в Telegram и при необходимости введите пароль двухэтапной проверки.
Отметьте группы, задайте текст поиска или оставьте поле пустым для чтения
последних сообщений. Нажмите «Показать сообщения».

Подключение общее для всех администраторов. Админка работает в одном процессе,
хранит сессию отдельно от консольной утилиты в `data/telegram.session` и шифрует
её ключом, полученным из ADMIN_SECRET_KEY. Перед сменой ключа нажмите
«Отключить аккаунт». Выход из админки сохраняет подключение Telegram.
