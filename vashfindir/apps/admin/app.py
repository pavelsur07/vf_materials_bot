from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram import Bot
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import PlainTextResponse

from vashfindir.apps.admin.auth import AuthMiddleware
from vashfindir.apps.admin.routes import (
    ai,
    attribution,
    auth_pages,
    leads,
    pages,
    recordings,
    slides,
    telegram_search,
)
from vashfindir.core.config import Settings
from vashfindir.integrations.s3_storage import S3Storage
from vashfindir.integrations.telegram_delivery import TelegramDelivery
from vashfindir.modules.leads.use_cases import NotifyLeadUseCase
from vashfindir.modules.slides.use_cases import QueueSlideGenerationUseCase
from vashfindir.modules.telegram_search.admin import AdminTelegram

TEMPLATES_DIR = Path(__file__).parent / "templates"


def create_admin_app(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    lead_notify_use_case: NotifyLeadUseCase | None = None,
    slide_generation_use_case: QueueSlideGenerationUseCase | None = None,
    telegram_bot: Bot | None = None,
    recordings_storage: S3Storage | None = None,
) -> FastAPI:
    telegram_search_service = AdminTelegram(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await telegram_search_service.close()
            if telegram_bot is not None:
                await telegram_bot.session.close()

    app = FastAPI(
        title="VF Admin",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.telegram_search = telegram_search_service
    app.include_router(telegram_search.router)
    app.state.session_factory = session_factory
    app.state.templates = Jinja2Templates(
        directory=[TEMPLATES_DIR, Path(__file__).parents[1] / "templates"]
    )
    app.state.lead_notify_use_case = lead_notify_use_case
    app.state.slide_generation_use_case = slide_generation_use_case
    app.state.recordings_storage = recordings_storage
    app.state.attribution_delivery = (
        TelegramDelivery(telegram_bot, settings.attribution_magnet_dir)
        if telegram_bot is not None
        else None
    )

    # Starlette runs the last added middleware first, so SessionMiddleware
    # wraps AuthMiddleware and request.session is already populated there.
    app.add_middleware(AuthMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.admin_secret_key,
        https_only=True,
        same_site="lax",
    )

    app.mount(
        "/admin/static",
        StaticFiles(directory=Path(__file__).parents[1] / "static"),
        name="static",
    )
    app.include_router(auth_pages.router)
    app.include_router(pages.router)
    app.include_router(leads.router)
    app.include_router(slides.router)
    app.include_router(ai.router)
    app.include_router(recordings.router)
    app.include_router(attribution.router)

    @app.get("/admin/health")
    async def health() -> PlainTextResponse:
        return PlainTextResponse("ok")

    return app
