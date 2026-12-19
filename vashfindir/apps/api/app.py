import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram import Bot
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import PlainTextResponse

from vashfindir.apps.api.routes import docs, editorial, leads
from vashfindir.core.config import Settings
from vashfindir.domain.editorial.commands import configure_clients
from vashfindir.integrations.s3_storage import create_s3_storage
from vashfindir.modules.leads.use_cases import NotifyLeadUseCase

TEMPLATES_DIR = Path(__file__).parent / "templates"

API_DESCRIPTION = (
    "Публичный API платформы «Ваш Финдир» для бизнес-интеграций. "
    "Аутентификация через `x-api-token`. Заголовок `x-lead-token` доступен только для лидов."
)


def create_api_app(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    lead_notify_use_case: NotifyLeadUseCase | None = None,
    telegram_bot: Bot | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            if settings.editorial_ready:
                async with session_factory() as session:
                    await configure_clients(session, settings)
                app.state.editorial_storage = await asyncio.to_thread(create_s3_storage, settings)
            yield
        finally:
            if telegram_bot is not None:
                await telegram_bot.session.close()

    # Пустой api_docs_path — docs выключены; иначе Swagger UI живёт ровно на этом
    # пути, ReDoc и openapi.json — под ним. nginx закрывает ветку basic auth'ом.
    raw_docs_path = settings.api_docs_path.strip().strip("/")
    docs_root = f"/{raw_docs_path}" if raw_docs_path else ""

    app = FastAPI(
        title="VF API",
        description=API_DESCRIPTION,
        version="1.0.0",
        docs_url=docs_root or None,
        redoc_url=f"{docs_root}/redoc" if docs_root else None,
        openapi_url=f"{docs_root}/openapi.json" if docs_root else None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.lead_notify_use_case = lead_notify_use_case
    app.state.templates = Jinja2Templates(
        directory=[TEMPLATES_DIR, Path(__file__).parents[1] / "templates"]
    )

    app.include_router(leads.router)
    if settings.editorial_enabled:
        app.include_router(editorial.router)
    if docs_root:
        app.mount(
            "/api/static",
            StaticFiles(directory=Path(__file__).parents[1] / "static"),
            name="static",
        )
        app.include_router(docs.router)

    @app.get("/healthz")
    async def health() -> PlainTextResponse:
        return PlainTextResponse("ok")

    return app
