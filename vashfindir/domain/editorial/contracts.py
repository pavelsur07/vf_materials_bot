from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


Story = Annotated[str, Field(pattern=r"\S", max_length=2000)]


class Prepare(StrictModel):
    article_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    article_version: int | None = Field(ge=1)
    title: str = Field(max_length=200)
    body: str = Field(pattern=r"\S", max_length=100000)
    body_format: Literal["markdown", "plain"]
    rubric: str = Field(default="", max_length=200)


class Generate(StrictModel):
    approved_story: Story


class Suggestions(StrictModel):
    title: str = Field(pattern=r"\S", max_length=200)
    meta_title: str = Field(pattern=r"\S", max_length=70)
    meta_description: str = Field(pattern=r"\S", max_length=170)
    excerpt: str = Field(pattern=r"\S", max_length=300)
    slug: str = Field(pattern="^[a-z0-9]+(-[a-z0-9]+)*$", max_length=150)
    cover_story: Story


class Receipt(BaseModel):
    id: str
    resource: Literal["preparation", "cover"]
    status_url: str


MESSAGES = {
    "invalid_token": "Недействительный токен.",
    "insufficient_scope": "Недостаточно прав.",
    "invalid_input": "Проверьте параметры запроса.",
    "not_found": "Ресурс не найден.",
    "expired": "Срок хранения истёк.",
    "idempotency_conflict": "Ключ уже использован для другой команды.",
    "preparation_not_ready": "Дождитесь завершения подготовки статьи.",
    "cover_not_ready": "Дождитесь создания обложки.",
    "resource_failed": "Задача завершилась с ошибкой.",
    "rate_limited": "Достигнут лимит запросов.",
    "budget_exceeded": "Исчерпан бюджет генераций.",
    "unavailable": "Сервис временно недоступен.",
    "provider_auth": "Провайдер отклонил авторизацию.",
    "provider_outcome_unknown": "Исход неизвестен. Возможна повторная оплата.",
    "provider_unavailable": "Провайдер временно недоступен.",
    "invalid_content": "Провайдер отклонил запрос.",
    "input_too_long": "Материал превышает контекст модели.",
    "invalid_model_output": "Модель вернула некорректный результат.",
    "storage_error": "Не удалось сохранить файл.",
    "internal_error": "Внутренняя ошибка сервиса.",
}


class Failure(BaseModel):
    code: str
    message: str
    retryable: bool
    request_id: str = Field(default_factory=lambda: str(uuid4()))


class EditorialError(Exception):
    def __init__(self, code: str, status: int = 500, retryable: bool = False):
        super().__init__(code)
        self.status = status
        self.failure = Failure(code=code, message=MESSAGES[code], retryable=retryable)
