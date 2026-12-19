from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class EditorialClient(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    token_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    scopes: list[Literal["editorial:read", "editorial:prepare", "editorial:generate_cover"]]
    daily_limit: int = Field(gt=0)
    daily_budget: int = Field(gt=0)
    variant_limit: int = Field(gt=0)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str = ""
    telegram_api_id: int = Field(default=0, ge=0)
    telegram_api_hash: SecretStr = SecretStr("")
    mode: Literal["polling", "webhook"] = "polling"

    channel_id: int = Field(default=0, alias="TELEGRAM_CHANNEL_ID")
    channel_url: str = Field(default="", alias="TELEGRAM_CHANNEL_URL")
    leadmagnet_url: str = ""

    # Релей уведомлений о лидах: сайт на RU-хостинге не достаёт до api.telegram.org
    # (блокировка), поэтому шлёт готовый текст сюда, а бот пересылает его в Telegram.
    lead_api_token: str = ""
    leads_chat_id: int = 0
    leads_topic_id: int = 0

    webhook_host: str = "https://mybots.vashfindir.ru"
    webhook_path: str = "/vashfindir"
    webhook_secret: str = ""

    webapp_host: str = "127.0.0.1"
    webapp_port: int = 8081

    admin_host: str = "127.0.0.1"
    admin_port: int = 8082
    admin_secret_key: str = ""
    admin_username: str = "admin"
    admin_password_hash: str = ""

    # Публичный API для бизнес-интеграций (python -m vashfindir.apps.api)
    api_host: str = "127.0.0.1"
    api_port: int = 8083
    api_token: str = ""
    editorial_enabled: bool = False
    editorial_api_token: SecretStr = SecretStr("")
    editorial_clients: list[EditorialClient] = Field(default_factory=list)
    editorial_text_url: str = ""
    editorial_text_api_key: SecretStr = SecretStr("")
    editorial_share_image_key: bool = False
    editorial_text_model: str = ""
    editorial_alt_model: str = ""
    editorial_timeout_seconds: float = Field(default=90, gt=0)
    editorial_text_cost: int = Field(default=0, ge=0)
    editorial_cover_cost: int = Field(default=0, ge=0)
    editorial_alt_cost: int = Field(default=0, ge=0)
    editorial_currency: str = Field(default="RUB", pattern="^[A-Z]{3}$")
    editorial_tariff_version: str = "v1"

    @property
    def editorial_key(self) -> SecretStr:
        if not self.editorial_share_image_key:
            return self.editorial_text_api_key
        # Never forward the image credential to an independently configured host.
        if (
            self.image_provider_url == "https://api.openai.com/v1/images/generations"
            and self.editorial_text_url == "https://api.openai.com/v1/chat/completions"
        ):
            return SecretStr(self.image_provider_api_key)
        return SecretStr("")

    @property
    def editorial_ready(self) -> bool:
        return bool(
            self.editorial_enabled
            and self.worker_enabled
            and (self.editorial_clients or self.editorial_api_token.get_secret_value().strip())
            and self.editorial_text_cost
            and self.editorial_cover_cost
            and self.editorial_text_url
            and self.editorial_key.get_secret_value()
            and self.editorial_text_model
            and self.image_provider_configured
            and self.s3_endpoint_url
            and self.s3_bucket
            and self.s3_region
            and self.s3_access_key_id
            and self.s3_secret_access_key.get_secret_value()
        )

    # Корень документации API: Swagger UI на <путь>, ReDoc на <путь>/redoc,
    # openapi.json на <путь>/openapi.json. «» — docs выключены. Открытый доступ
    # закрывается basic auth на nginx (креды — API_DOCS_USER/API_DOCS_PASSWORD).
    api_docs_path: str = ""

    # Фоновый воркер (python -m vashfindir.apps.worker): забирает задачи из очереди jobs
    worker_enabled: bool = False

    attribution_enabled: bool = False
    attribution_bootstrap_admin_tg_ids: list[int] = Field(default_factory=list)
    attribution_secret_key: SecretStr = SecretStr("")
    attribution_magnet_dir: str = "./data/lead_magnets"
    attribution_bot_username: str = ""

    # Генерация изображений слайдов; пустые URL и ключ включают mock-режим
    image_provider_url: str = ""
    image_provider_api_key: str = ""
    image_provider_model: str = Field(default="gpt-image-2.5-flare", min_length=1)
    image_provider_timeout_seconds: float = Field(default=120.0, gt=0)
    image_provider_retry_attempts: int = Field(default=2, ge=1, le=5)
    image_provider_retry_backoff_seconds: float = Field(default=1.0, ge=0)

    # Архив записей созвонов: Zoom → S3. Модуль включается, когда заполнены все
    # параметры Zoom и S3 (см. recordings_configured); отдельного флага нет.
    zoom_account_id: str = ""
    zoom_client_id: str = ""
    zoom_client_secret: SecretStr = SecretStr("")
    s3_endpoint_url: str = ""
    s3_region: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: SecretStr = SecretStr("")
    recordings_sync_lookback_days: int = Field(default=3, ge=1, le=30)
    recordings_tmp_dir: str = "./data/tmp/recordings"

    database_url: str = "sqlite+aiosqlite:///./data/vf_materials_bot.db"

    glitchtip_dsn: str = ""
    glitchtip_environment: str = "production"
    glitchtip_traces_sample_rate: float = 0.0

    @property
    def webhook_url(self) -> str:
        return f"{self.webhook_host.rstrip('/')}{self.webhook_path}"

    @property
    def image_provider_configured(self) -> bool:
        return bool(self.image_provider_url.strip() and self.image_provider_api_key.strip())

    @property
    def recordings_configured(self) -> bool:
        values = (
            self.zoom_account_id,
            self.zoom_client_id,
            self.zoom_client_secret.get_secret_value(),
            self.s3_endpoint_url,
            self.s3_region,
            self.s3_bucket,
            self.s3_access_key_id,
            self.s3_secret_access_key.get_secret_value(),
        )
        return all(value.strip() for value in values)

    @field_validator("telegram_api_id", "leads_chat_id", "leads_topic_id", mode="before")
    @classmethod
    def _blank_int_to_zero(cls, value: object) -> object:
        # Пустая строка в .env (= «не задано») означает 0, а не ошибку парсинга int
        return 0 if value == "" else value


def get_settings() -> Settings:
    return Settings()
