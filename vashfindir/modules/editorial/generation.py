import asyncio
import json
from collections.abc import Awaitable, Callable

from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from vashfindir.agents.concrete.article_preparation import ArticleResult
from vashfindir.agents.registry import AgentRegistry
from vashfindir.db.models import EditorialCover, EditorialPreparation, GenerationAttempt, Job
from vashfindir.domain.editorial.commands import COVER
from vashfindir.domain.editorial.contracts import EditorialError, StrictModel
from vashfindir.domain.editorial.images import normalize_cover
from vashfindir.domain.editorial.lifecycle import (
    Resource,
    command_for,
    finish,
    received,
    record_attempt,
)
from vashfindir.domain.editorial.settings import custom_prompt
from vashfindir.domain.jobs import utcnow
from vashfindir.integrations.image_generator import ImageGenerationError, ImageGenerator
from vashfindir.integrations.s3_storage import S3Storage
from vashfindir.integrations.text_generator import TextError, TextGenerator, TextResult


class Alt(StrictModel):
    alt: str = Field(pattern=r"\S", max_length=160)


def provider_error(exc: Exception) -> str:
    if isinstance(exc, TextError) and exc.context_limit:
        return "input_too_long"
    status = None
    if isinstance(exc, TextError):
        status = exc.status
    elif isinstance(exc, ImageGenerationError):
        status = exc.status_code
        if exc.error_code == "insufficient_quota":
            return "budget_exceeded"
    if status in {401, 403}:
        return "provider_auth"
    if status == 429:
        return "provider_unavailable"
    if status in {400, 422}:
        return "invalid_content"
    return "provider_outcome_unknown"


async def dispatch[T](
    session: AsyncSession,
    row: Resource,
    stage: str,
    number: int,
    invoke: Callable[[], Awaitable[T]],
) -> tuple[T, GenerationAttempt]:
    command = await command_for(session, row)
    attempt = record_attempt(row, command, stage, number)
    session.add(attempt)
    await session.commit()
    try:
        result = await invoke()
    except Exception as exc:
        code = provider_error(exc)
        attempt.error_code = code
        attempt.finished_at = utcnow()
        if code == "provider_outcome_unknown":
            attempt.phase = "unknown"
        else:
            attempt.phase = "rejected"
            attempt.amount_minor = 0
        raise EditorialError(code) from None
    cost = row.alt_cost if isinstance(row, EditorialCover) and stage == "alt" else command.unit_cost
    received(attempt, cost, None)
    return result, attempt


def track_text(attempt: GenerationAttempt, result: TextResult) -> None:
    attempt.input_tokens = result.input_tokens
    attempt.output_tokens = result.output_tokens
    attempt.provider_request_id = result.request_id


class GenerateEditorialUseCase:
    def __init__(
        self,
        agents: AgentRegistry,
        text: TextGenerator,
        images: ImageGenerator,
        storage: S3Storage,
        cover_prompt: str,
    ):
        self.agents = agents
        self.text = text
        self.images = images
        self.storage = storage
        self.cover_prompt = cover_prompt

    async def run(self, job: Job, session: AsyncSession) -> None:
        uid = json.loads(job.payload)["id"]
        row: Resource | None
        if job.type == COVER:
            row = await session.get(EditorialCover, uid)
        else:
            row = await session.get(EditorialPreparation, uid)
        if not row or row.job_id != job.id or row.status != "queued":
            return
        row.status = "running"
        row.started_at = utcnow()
        await session.commit()
        try:
            if isinstance(row, EditorialCover):
                if row.prompt_version != "v1" and not row.prompt_version.startswith("admin-"):
                    raise EditorialError("internal_error")
                await self._cover(session, row)
            else:
                if row.prompt_version not in {"v1", "v2"} and not row.prompt_version.startswith(
                    "admin-"
                ):
                    raise EditorialError("internal_error")
                await self._prepare(session, row)
        except EditorialError as exc:
            await finish(session, row, exc.failure.code)
            await session.commit()
            raise
        await finish(session, row)
        await session.commit()

    async def _prepare(self, session: AsyncSession, row: EditorialPreparation) -> None:
        prompt = await custom_prompt(session, "prepare", row.prompt_version)
        version = "v2" if prompt else row.prompt_version
        agent = self.agents.get(f"article_preparation:{version}")
        article = json.loads(row.input_json or "{}")
        query = json.dumps(
            {k: article.get(k) for k in ("title", "body", "body_format", "rubric")},
            ensure_ascii=False,
        )
        context = {"model": row.model}
        if prompt:
            context["prompt"] = prompt
        for number in (1, 2):
            result, attempt = await dispatch(
                session, row, "prepare", number, lambda: agent.run(query, context)
            )
            if not isinstance(result, ArticleResult):
                raise EditorialError("invalid_model_output")
            track_text(attempt, result.response)
            if result.suggestions:
                row.suggestions_json = result.suggestions.model_dump_json()
                return
            attempt.error_code = "invalid_model_output"
            context["retained"] = json.dumps(result.retained)
        raise EditorialError("invalid_model_output")

    async def _cover(self, session: AsyncSession, row: EditorialCover) -> None:
        prompt = await custom_prompt(session, "cover", row.prompt_version)
        style = prompt.rstrip() + "\n" if prompt else self.cover_prompt
        result, attempt = await dispatch(
            session,
            row,
            "cover",
            1,
            lambda: self.images.generate(
                prompt=style + (row.approved_story or ""),
                negative_prompt="",
                model=row.model,
                width=1536,
                height=1024,
            ),
        )
        attempt.provider_request_id = result.provider_request_id
        try:
            data = await asyncio.to_thread(normalize_cover, result.content)
        except Exception:
            attempt.error_code = "invalid_model_output"
            raise EditorialError("invalid_model_output") from None
        row.size_bytes = len(data)
        row.width, row.height = 1200, 675
        await session.commit()
        try:
            await self.storage.put_cover(row.object_key, data)
        except Exception:
            raise EditorialError("storage_error") from None
        model = row.alt_model
        if model:
            try:
                caption, alt_attempt = await dispatch(
                    session,
                    row,
                    "alt",
                    2,
                    lambda: self.text.generate(
                        model,
                        "Опиши видимое на изображении по-русски.",
                        "Напиши краткий alt до 160 символов.",
                        Alt.model_json_schema(),
                        data,
                    ),
                )
                track_text(alt_attempt, caption)
                row.alt = Alt.model_validate_json(caption.content).alt
            except EditorialError:
                return
            except ValidationError:
                alt_attempt.error_code = "invalid_model_output"
