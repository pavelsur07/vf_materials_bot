import asyncio
from pathlib import Path

from aiohttp import ClientSession

from vashfindir.agents.concrete.article_preparation import ArticlePreparationAgent
from vashfindir.agents.registry import AgentRegistry
from vashfindir.core.config import Settings
from vashfindir.integrations.openai_compatible_image_generator import OpenAICompatibleImageGenerator
from vashfindir.integrations.s3_storage import create_s3_storage
from vashfindir.integrations.text_generator import TextGenerator
from vashfindir.modules.editorial.generation import GenerateEditorialUseCase
from vashfindir.modules.editorial.maintenance import EditorialMaintenance


async def build_editorial(
    settings: Settings, http: ClientSession
) -> tuple[GenerateEditorialUseCase, EditorialMaintenance]:
    directory = Path(__file__).parents[2] / "prompts" / "editorial"
    text = TextGenerator(
        http,
        settings.editorial_text_url,
        settings.editorial_key.get_secret_value(),
        settings.editorial_timeout_seconds,
    )
    agents = AgentRegistry()
    for version in ("v1", "v2"):
        path = directory / "preparation" / f"{version}.md"
        prompt = await asyncio.to_thread(path.read_text, encoding="utf-8")
        agents.register(ArticlePreparationAgent(text, prompt, version=version))
    images = OpenAICompatibleImageGenerator(
        http,
        url=settings.image_provider_url,
        api_key=settings.image_provider_api_key,
        timeout_seconds=settings.image_provider_timeout_seconds,
        max_attempts=1,
    )
    storage = await asyncio.to_thread(create_s3_storage, settings)
    style = await asyncio.to_thread((directory / "cover/v1.md").read_text, encoding="utf-8")
    return GenerateEditorialUseCase(agents, text, images, storage, style), EditorialMaintenance(
        storage
    )
